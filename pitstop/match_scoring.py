# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""How strongly a bank line points at a document.

No signal decides alone: an amount, a typed invoice number and a name in the label are each weak, and
only their combination makes a suggestion strong enough to preselect. Thresholds and weights were
backtested on the reconciliation history of several production sites.
"""

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from functools import cached_property, lru_cache
from pathlib import Path

from rapidfuzz import fuzz, process
from rapidfuzz.distance import OSA, DamerauLevenshtein

SHOW_THRESHOLD = 0.35
PRESELECT_THRESHOLD = 0.8
# Preselect only when no document of another party comes within this distance of the best one
PRESELECT_LEAD = 0.15

# How much each signal can contribute to the confidence, on its own
REFERENCE_WEIGHT = 0.75
AMOUNT_WEIGHT = 0.6
NAME_WEIGHT = 0.5
HISTORY_WEIGHT = 0.5

SAME_AMOUNT = 1.0
INVOICE_TOTAL = 0.8  # the invoice's full total, although part of it is already paid
ROUNDED_AMOUNT = 0.7  # within ROUNDING_TOLERANCE: 200 paid for 200.10
MISTYPED_AMOUNT = 0.4  # one digit wrong or two swapped: 1520 paid for 1250
AMOUNT_LESS_FEES = 0.3  # within FEES_TOLERANCE
ROUNDING_TOLERANCE = 0.005  # of the amount, and at least 1
FEES_TOLERANCE = 0.03

NAME_IN_LABEL = 1.0
CONTACT_IN_LABEL = 0.8
SURNAME_IN_LABEL = 0.4
SAME_WORD_RATIO = 90  # rapidfuzz ratio above which two words are the same word misspelt
# Shorter starts of a word, `ENG` or `INTE`, begin too many other words
MIN_TRUNCATED_WORD_LENGTH = 5

EXACT = 1.0
YEAR_AND_COUNTER = 0.9
ONE_TYPO = 0.7
BARE_COUNTER = 0.5
TWO_TYPOS = 0.4
# Documents whose reference scores within this margin of the best one share its evidence
TIE_MARGIN = 0.15
# Below this, a reference only counts when the amount or a name backs it up
WEAK_REFERENCE = ONE_TYPO
# Shorter numbers are one typo away from too many others
MIN_LENGTH_FOR_ONE_TYPO = 8
MIN_LENGTH_FOR_TWO_TYPOS = 12
# rapidfuzz partial ratio under which a number cannot be one or two typos away: skips the costly search
TYPO_SEARCH_PREFILTER = 80

# `VIR-IL-0042` or `FAC 2026 0042`; a bank label pasted into a reference field runs longer
MAX_IDENTIFIER_WORDS = 3
# A word found in more than this share of the account's labels is boilerplate, unless it names few parties
COMMON_LABEL_WORD_SHARE = 0.02
MIN_COMMON_LABEL_WORD_COUNT = 3
MAX_PARTIES_SHARING_A_NAME_WORD = 2
# Legal forms, titles and articles: one file per language, all of them loaded since a French company also pays
# `Google Ireland Limited`
GENERIC_NAME_WORDS_DIRECTORY = Path(__file__).parent / "generic_name_words"
GENERIC_NAME_WORDS = frozenset(
	word
	for path in GENERIC_NAME_WORDS_DIRECTORY.glob("*.txt")
	for line in path.read_text(encoding="utf-8").splitlines()
	if (word := line.split("#")[0].strip())
)
if not GENERIC_NAME_WORDS:
	raise ImportError(
		f"No word list in {GENERIC_NAME_WORDS_DIRECTORY}: reinstall pitstop, its .txt files are gone"
	)
# Party names are scored for every open document of every line: glue each once, within a worker's memory
GLUED_NAMES_CACHE_SIZE = 10_000
SIMILAR_LABEL = 0.5
# An account seen paying for more parties than this is a platform, a family or CAF: it identifies none
MAX_PARTIES_SHARING_AN_ACCOUNT = 2
# How much of its confidence a party loses once the user corrected it away on similar lines
CORRECTION_DAMPING = 0.5
# On three sites' reconciled history, 95 to 99% of invoices are posted at most 3 to 5 days after the money
# arrives (prepayments, value-date lag). Later than that, a document is likelier the next bill than this one's,
# yet one site still had 4% of its matches invoiced weeks or months later: a mild cut, not a veto. Documents
# posted long BEFORE the line are routine (arrears paid late) and backtested no better with a penalty.
MAX_DAYS_POSTED_AFTER_PAYMENT = 5
POSTED_AFTER_PAYMENT_DAMPING = 0.2

# A card or platform settlement pays out the receipts of one to three days, within a week
MAX_BATCH_DAYS = 3
MAX_SETTLEMENT_DELAY = 7
MAX_SETTLEMENT_FEE = 0.035
# Consecutive receipts deposited together, all modes mixed, posted within this many days
MAX_RUN_DELAY = 45


# Each line's label and every party's name are normalized again for each document scored against them
@lru_cache(maxsize=GLUED_NAMES_CACHE_SIZE)
def normalize(text: str | None) -> str:
	text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().upper()
	return re.sub(r"[^A-Z0-9]+", " ", text).strip()


def words(text: str | None) -> set[str]:
	return {word for word in normalize(text).split() if len(word) >= 3 and not word.isdigit()}


def compact(text: str | None) -> str:
	return normalize(text).replace(" ", "")


def _generic_bounds(tokens: list[str]) -> tuple[list[int], list[int]]:
	"""Where a name can start and end once legal forms, titles and articles leave its ends, `S.A.R.L.` counting
	as one: `SCI Les Roses SARL` can start at its first, second or third word and end after its third or fourth."""
	starts, ends = [0], [len(tokens)]
	for position in range(1, len(tokens)):
		if any("".join(tokens[start:position]) in GENERIC_NAME_WORDS for start in starts):
			starts.append(position)
	for position in range(len(tokens) - 1, 0, -1):
		if any("".join(tokens[position:end]) in GENERIC_NAME_WORDS for end in ends):
			ends.append(position)
	return starts, ends


@lru_cache(maxsize=GLUED_NAMES_CACHE_SIZE)
def glued_names(name: str | None) -> frozenset[str]:
	"""A name as banks often print it, its words run together, with or without its generic ends:
	`The Green Grocer Ltd` becomes `THEGREENGROCERLTD`, `THEGREENGROCER`, `GREENGROCERLTD` or `GREENGROCER`.

	Only runs of two words or more holding a real word: initials like `T.P.E.` would glue into `TPE`, found in
	every card label.
	"""
	tokens = normalize(name).split()
	starts, ends = _generic_bounds(tokens)
	runs = [tokens[start:end] for start in starts for end in ends if end - start >= 2]
	return frozenset("".join(run) for run in runs if words(" ".join(run)) - GENERIC_NAME_WORDS)


def confidence(
	reference: float = 0,
	amount: float = 0,
	name: float = 0,
	history: float = 0,
	corrected: float = 0,
	days_after: int = 0,
) -> float:
	"""`days_after`: how long after the bank line the document was posted, negative when before."""
	score = 1 - (
		(1 - REFERENCE_WEIGHT * reference)
		* (1 - AMOUNT_WEIGHT * amount)
		* (1 - NAME_WEIGHT * name)
		* (1 - HISTORY_WEIGHT * history)
	)
	if is_damped(reference, corrected):
		score *= 1 - CORRECTION_DAMPING * corrected
	if is_posted_after_payment(reference, days_after):
		score *= 1 - POSTED_AFTER_PAYMENT_DAMPING
	return score


def is_damped(reference: float, corrected: float) -> bool:
	"""A label quoting the document's number outweighs any past correction."""
	return bool(corrected) and reference < YEAR_AND_COUNTER


def is_posted_after_payment(reference: float, days_after: int) -> bool:
	"""A label quoting the document's number outweighs its date."""
	return days_after > MAX_DAYS_POSTED_AFTER_PAYMENT and reference < YEAR_AND_COUNTER


def amount_grade(paid: float, outstanding: float, grand_total: float) -> float:
	paid, outstanding, grand_total = abs(paid), abs(outstanding), abs(grand_total)
	if not paid or not outstanding:
		return 0.0
	if abs(paid - outstanding) < 0.005:
		return SAME_AMOUNT
	if abs(paid - grand_total) < 0.005:
		return INVOICE_TOTAL
	if abs(paid - outstanding) <= max(1, ROUNDING_TOLERANCE * outstanding):
		return ROUNDED_AMOUNT
	paid_digits, outstanding_digits = f"{paid:.2f}", f"{outstanding:.2f}"
	# Same length only: a missing or extra digit is a tenfold difference, not a slip
	if (
		len(paid_digits) == len(outstanding_digits)
		and DamerauLevenshtein.distance(paid_digits, outstanding_digits) == 1
	):
		return MISTYPED_AMOUNT
	if abs(paid - outstanding) <= FEES_TOLERANCE * outstanding:
		return AMOUNT_LESS_FEES
	return 0.0


@dataclass(frozen=True)
class Reference:
	"""A document number, split so that `ACC-SINV-2026-00123` can be found as `2026-123`."""

	key: str
	compact: str
	year: str
	counter: str
	words: tuple

	@cached_property
	def letters(self) -> str:
		return "".join(word for word in self.words if word.isalpha())

	@classmethod
	def parse(cls, key: str, number: str) -> "Reference":
		number_words = normalize(number).split()
		counter_words = number_words
		if _is_amendment_suffix(number_words):
			# `ACC-SINV-2026-00123-1` is amendment 1 of invoice 123: customers still write 123
			counter_words = number_words[:-1]
		counter = counter_words[-1].lstrip("0") if counter_words and counter_words[-1].isdigit() else ""
		year = next((word for word in counter_words[:-1] if _is_year(word)), "")
		return cls(key, "".join(number_words), year, counter, tuple(number_words))


def _is_year(word: str) -> bool:
	return bool(re.fullmatch(r"(19|20)\d\d", word))


def _is_amendment_suffix(number_words: list[str]) -> bool:
	return (
		len(number_words) >= 3
		and number_words[-1].isdigit()
		and len(number_words[-1]) <= 2
		and number_words[-2].isdigit()
		and not _is_year(number_words[-2])
	)


def reference_evidence(
	label: str, references: list[Reference], amount: float, dates: list
) -> dict[str, float]:
	"""Evidence per document key that the label designates it.

	The search runs over open AND closed documents: a typo landing between two consecutive invoice
	numbers, or on an invoice already paid, must not count as a match for an open neighbour.
	"""
	return ReferenceIndex(references).evidence(label, amount, dates)


class ReferenceIndex:
	"""The document numbers searched in every line's label, with what the search draws from all of them
	computed once for every line of the account."""

	def __init__(self, references: list[Reference]):
		self.references = references
		self.series_words = frozenset(word for ref in references for word in ref.words if word.isalpha())
		self.typo_searched = [
			index for index, ref in enumerate(references) if len(ref.compact) >= MIN_LENGTH_FOR_ONE_TYPO
		]
		self.typo_needles = [references[index].compact for index in self.typo_searched]

	def evidence(self, label: str, amount: float, dates: list) -> dict[str, float]:
		label = normalize(label)
		searched = SearchedLabel(label, _numbers_outside_noise(label, amount, dates))
		typos = self.typo_distances(searched)
		scores = {}
		for index, reference in enumerate(self.references):
			# Every form but a typo holds the number or its counter verbatim
			if (
				index not in typos
				and reference.counter not in searched.compact
				and reference.compact not in searched.compact
			):
				continue
			score = _reference_score(reference, searched, self.series_words, typos.get(index))
			if score > scores.get(reference.key, 0):
				scores[reference.key] = score
		if not scores:
			return {}
		top = max(scores.values())
		contenders = [key for key, score in scores.items() if score >= top - TIE_MARGIN]
		return {key: scores[key] / len(contenders) for key in contenders}

	def typo_distances(self, label: "SearchedLabel") -> dict[int, int]:
		"""Reference index -> typos between its number and the closest stretch of the label, two at most.

		One rapidfuzz call screens every number: a partial ratio under the prefilter cannot be two typos away.
		Then one call per stretch of the label measures the numbers left, with OSA: bit-parallel and ten times
		faster than Damerau-Levenshtein, which it only exceeds when a swapped pair is edited again.
		"""
		near = process.extract(
			label.compact,
			self.typo_needles,
			scorer=fuzz.partial_ratio,
			score_cutoff=TYPO_SEARCH_PREFILTER,
			limit=None,
		)
		by_length = defaultdict(list)
		for needle, _score, position in near:
			by_length[len(needle)].append((self.typo_searched[position], needle))
		distances = {}
		for length, numbers in by_length.items():
			needles = [needle for _index, needle in numbers]
			for window in label.windows(length):
				for _needle, distance, position in process.extract(
					window, needles, scorer=OSA.distance, score_cutoff=2, limit=None
				):
					index = numbers[position][0]
					distances[index] = min(distance, distances.get(index, distance))
		return distances


def is_identifier(number: str, compact_labels: list[str]) -> bool:
	"""A cheque, transfer or order number, not bank text copied into the field nor found in many labels.

	A payment created from a standing order often carries the order's fixed reference: it says who pays,
	not which document is paid, and would match every month's label.
	"""
	number_words = normalize(number).split()
	compact_number = "".join(number_words)
	if not 0 < len(number_words) <= MAX_IDENTIFIER_WORDS or sum(char.isdigit() for char in compact_number) < 3:
		return False
	most = max(3, COMMON_LABEL_WORD_SHARE * len(compact_labels))
	return _labels_containing(compact_number, "\n".join(compact_labels), most) <= most


def _labels_containing(needle: str, labels: str, most: float) -> int:
	"""How many of the newline-separated labels hold the needle, counting no further than past `most`: every
	document number is looked for in every label of the account."""
	count, start = 0, 0
	while count <= most and (found := labels.find(needle, start)) != -1:
		count += 1
		start = labels.find("\n", found) + 1
		if not start:
			break
	return count


def _numbers_outside_noise(label: str, amount: float, dates: list) -> list[str]:
	"""Standalone numbers of the label, minus the transaction's own amount and dates."""
	noise = {f"{abs(amount):.2f}".replace(".", ""), str(int(abs(amount)))}
	for date in dates:
		noise |= {date.strftime(fmt) for fmt in ("%d%m%y", "%d%m%Y", "%Y%m%d", "%y%m%d")}
	return [run for run in re.findall(r"\d+", label) if run not in noise]


class SearchedLabel:
	"""A normalized label in the forms the reference search needs, computed once for all documents."""

	def __init__(self, label: str, runs: list[str]):
		self.text = label
		self.compact = compact(label)
		self.runs = runs
		self.word_edges = {0}
		position = 0
		for word in label.split():
			position += len(word)
			self.word_edges.add(position)

	def windows(self, length: int) -> set[str]:
		"""The stretches of the label a number of this length can be typed as: one character more or less."""
		return {
			self.compact[start : start + size]
			for size in (length - 1, length, length + 1)
			for start in range(max(1, len(self.compact) - size + 1))
		}


def _reference_score(
	reference: Reference, label: SearchedLabel, series_words: frozenset, typos: int | None
) -> float:
	if len(reference.compact) >= 4 and _contains_whole_number(label, reference.compact):
		return EXACT
	# The counter's digits appear verbatim in any year-and-counter form: skip the regexes otherwise
	if (
		reference.year
		and reference.counter
		and reference.counter in label.compact
		and _year_and_counter_found(reference, label.text, series_words)
	):
		return YEAR_AND_COUNTER
	if typos == 1:
		return ONE_TYPO
	if typos == 2 and len(reference.compact) >= MIN_LENGTH_FOR_TWO_TYPOS:
		return TWO_TYPOS
	if len(reference.counter) >= 3 and any(run.lstrip("0") == reference.counter for run in label.runs):
		return BARE_COUNTER
	return 0.0


def _contains_whole_number(label: SearchedLabel, needle: str) -> bool:
	"""`FA20261` must not match inside `FA202612`, but may end where the label had a space."""
	if needle not in label.compact:
		return False
	for found in re.finditer(re.escape(needle), label.compact):
		start, end = found.span()
		starts_clean = start in label.word_edges or not label.compact[start - 1].isdigit()
		ends_clean = end in label.word_edges or not label.compact[end].isdigit()
		if starts_clean and ends_clean:
			return True
	return False


def _year_and_counter_found(reference: Reference, label: str, series_words: frozenset) -> bool:
	"""`2026-123` or `SINV 26 00123`, never a date like `25/01` for counter 1 of 2025.

	Without the series letters the year must be written in full and the counter have 3+ digits,
	otherwise `ACC-PAY-2025-00001` would match every label dated 25/01 and every `FAC-2025-00001`.
	"""
	counter = rf"\D?0*{reference.counter}(?!\d)"
	years = f"(?:{reference.year}|{reference.year[2:]})"
	if reference.letters and re.search(rf"{reference.letters}{years}{counter}", label.replace(" ", "")):
		return True
	if len(reference.counter) < 3:
		return False
	other_series = series_words - set(reference.words)
	for found in re.finditer(rf"(?<![\dA-Z]){reference.year}{counter}", label):
		preceding = label[: found.start()].split()[-1:]
		if not (preceding and preceding[0] in other_series):
			return True
	return False


class Vocabulary:
	"""Which words of a label can identify a party.

	A word repeated across the account's labels is boilerplate (the company's own name, the bank's
	wording, a city) unless it belongs to at most two parties: then it is the name of a regular payer.
	"""

	def __init__(self, labels: list[str], party_names: list[str]):
		self.label_frequency = Counter(word for label in labels for word in words(label))
		# On a young account, a word seen in a couple of labels is still nobody's boilerplate
		self.common_threshold = max(MIN_COMMON_LABEL_WORD_COUNT, COMMON_LABEL_WORD_SHARE * len(labels))
		self.name_owners = Counter(word for name in party_names for word in words(name))

	def is_identifying(self, word: str) -> bool:
		if word in GENERIC_NAME_WORDS:
			return False
		return (
			self.label_frequency[word] <= self.common_threshold
			or 0 < self.name_owners[word] <= MAX_PARTIES_SHARING_A_NAME_WORD
		)

	def label_words(self, label: str) -> set[str]:
		return {word for word in words(label) if self.is_identifying(word)}


def name_grade(
	label: str,
	label_words: set[str],
	bank_party_name: str | None,
	party: str | None,
	party_name: str | None,
	contacts: list[tuple[str, str]],
	vocabulary: Vocabulary,
) -> float:
	"""How surely the label names the party: its name or code, a contact's full name, or a surname."""
	name_words = {word for word in words(party_name) if vocabulary.is_identifying(word)}
	found = {word for word in name_words if _word_found(word, label_words)}
	if name_words and len(found) >= min(2, len(name_words)):
		return NAME_IN_LABEL
	# A cut-off word only backs up a word found whole: `ENGIN` alone would name every `Engineering`
	if found and _cut_off_word_found(name_words - found, found, label, bank_party_name):
		return NAME_IN_LABEL
	# Exactly, without typo tolerance: `JEANDUPONT` is one letter away from `JEANNEDUPONT`, another person
	if glued_names(party_name) & label_words:
		return NAME_IN_LABEL
	if (
		bank_party_name
		and party_name
		and fuzz.token_sort_ratio(normalize(bank_party_name), normalize(party_name)) >= SAME_WORD_RATIO
	):
		return NAME_IN_LABEL
	if _code_in_label(party, label):
		return NAME_IN_LABEL
	best = 0.0
	for first_name, last_name in contacts:
		last, first = normalize(last_name), normalize(first_name)
		if len(last) >= 3 and vocabulary.is_identifying(last) and _word_found(last, label_words):
			if first and _word_found(first, label_words):
				return CONTACT_IN_LABEL
			best = SURNAME_IN_LABEL
	return best


def _code_in_label(party: str | None, label: str) -> bool:
	"""The party's code, `CUST-00042` written `CUST00042` or `cust 00042`, as whole words of the label.

	Only codes with digits: a party named by its name goes through the name rules and their rarity check.
	"""
	code_words = normalize(party).split()
	code = "".join(code_words)
	if len(code) < 5 or not any(char.isdigit() for char in code):
		return False
	pattern = r" ?".join(re.escape(word) for word in code_words)
	return bool(re.search(rf"(?<![A-Z0-9]){pattern}(?![A-Z0-9])", normalize(label)))


def _word_found(word: str, label_words: set[str]) -> bool:
	return word in label_words or (
		len(word) >= 5 and any(fuzz.ratio(word, other) >= SAME_WORD_RATIO for other in label_words)
	)


def _cut_off_word_found(missing: set[str], found: set[str], label: str, bank_party_name: str | None) -> bool:
	"""A missing name word cut off where a bank cuts a name at its field width, at the end of the label or of
	its party name: `FRANCISCO PEREZ ENGIN` for Engineering.

	Only at the end: in the middle, `MARTIN` is a whole name, not Martinez cut off. Unlike the words found whole,
	no rarity check: a regular payer's cut-off word recurs in every label, and the name word was checked already.
	"""
	ends = {
		field_words[-1]
		for field_words in (normalize(label).split(), normalize(bank_party_name).split())
		if field_words and len(field_words[-1]) >= MIN_TRUNCATED_WORD_LENGTH and field_words[-1] not in found
	}
	return any(word.startswith(end) for word in missing for end in ends)


@dataclass(frozen=True)
class PastLine:
	"""A line already reconciled: its identifying label words, its counterparty's account and some parties."""

	words: frozenset
	account: str
	parties: frozenset


def counterparty_account(iban: str | None, account_number: str | None) -> str:
	return compact(iban or account_number)


def shared_accounts(past_lines: list[PastLine]) -> set[str]:
	parties_by_account = defaultdict(set)
	for line in past_lines:
		if line.account:
			parties_by_account[line.account] |= line.parties
	return {
		account
		for account, parties in parties_by_account.items()
		if len(parties) > MAX_PARTIES_SHARING_AN_ACCOUNT
	}


def account_parties(account: str, past_lines: list[PastLine], ignored_accounts: set[str]) -> set:
	"""Parties that past lines from this very counterparty account went to."""
	if not account or account in ignored_accounts:
		return set()
	return {party for past in past_lines if past.account == account for party in past.parties}


def similar_line_parties(
	label_words: set[str], account: str, past_lines: list[PastLine], ignored_accounts: set[str]
) -> dict[str, float]:
	"""Parties of past lines like this one, weighted by likeness: the same counterparty account counts as
	the same line, otherwise the share of identifying label words in common.

	One similar line gives half the weight; two or more give it all.
	"""
	is_identifying = bool(account) and account not in ignored_accounts
	votes = Counter()
	for past in past_lines:
		if is_identifying and past.account == account:
			similarity = 1.0
		else:
			union = label_words | past.words
			similarity = len(label_words & past.words) / len(union) if union else 0
		if similarity >= SIMILAR_LABEL:
			for party in past.parties:
				votes[party] += similarity
	total = sum(votes.values())
	if not total:
		return {}
	support = min(1.0, total / 2)
	return {party: support * count / total for party, count in votes.items()}


@dataclass(frozen=True)
class Receipt:
	"""A payment already posted and not yet reconciled, that a settlement may pay out."""

	key: str
	amount: float
	posting_date: date
	mode_of_payment: str | None


@dataclass(frozen=True)
class Settlement:
	keys: tuple
	total: float
	fee: float


def settlement_batches(amount: float, paid_on: date, receipts: list[Receipt]) -> list[Settlement]:
	"""Groups of receipts one bank line pays out at once, the likeliest first.

	A card or platform batch is every receipt of one mode of payment over one to three days, paid whole
	or less a fee. Failing an exact batch, a run of consecutive receipts adding up to the amount: a deposit
	of cheques or cash collected over several days.
	"""
	amount_cents = _cents(amount)
	posted = [receipt for receipt in receipts if receipt.posting_date <= paid_on]
	exact, less_fees = _day_batches(amount_cents, paid_on, posted)
	if exact:
		return exact
	recent = [receipt for receipt in posted if (paid_on - receipt.posting_date).days <= MAX_RUN_DELAY]
	return _consecutive_run(amount_cents, recent) + less_fees


def _cents(amount: float) -> int:
	return round(abs(amount) * 100)


def _day_batches(amount_cents: int, paid_on: date, receipts: list[Receipt]):
	by_mode = defaultdict(list)
	for receipt in receipts:
		if (paid_on - receipt.posting_date).days <= MAX_SETTLEMENT_DELAY:
			by_mode[receipt.mode_of_payment or ""].append(receipt)
	exact, less_fees = [], []
	for pool in by_mode.values():
		dates = sorted({receipt.posting_date for receipt in pool})
		for start in dates:
			for end in dates:
				if not 0 <= (end - start).days < MAX_BATCH_DAYS:
					continue
				batch = [receipt for receipt in pool if start <= receipt.posting_date <= end]
				if len(batch) < 2:
					continue
				total = sum(_cents(receipt.amount) for receipt in batch)
				settlement = Settlement(
					tuple(receipt.key for receipt in batch), total / 100, (total - amount_cents) / 100
				)
				if total == amount_cents:
					exact.append(((-end.toordinal(), (end - start).days), settlement))
				elif 0 < total - amount_cents <= MAX_SETTLEMENT_FEE * total:
					less_fees.append((total - amount_cents, settlement))
	return (
		[settlement for _, settlement in sorted(exact, key=lambda ranked: ranked[0])],
		[settlement for _, settlement in sorted(less_fees, key=lambda ranked: ranked[0])],
	)


def _consecutive_run(amount_cents: int, receipts: list[Receipt]) -> list[Settlement]:
	ordered = sorted(receipts, key=lambda receipt: (receipt.posting_date, receipt.key))
	for end in range(len(ordered) - 1, 0, -1):
		total = _cents(ordered[end].amount)
		for start in range(end - 1, -1, -1):
			total += _cents(ordered[start].amount)
			if total == amount_cents:
				return [
					Settlement(tuple(receipt.key for receipt in ordered[start : end + 1]), total / 100, 0)
				]
			if total > amount_cents:
				break
	return []
