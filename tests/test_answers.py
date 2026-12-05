from scholarhunt.answers import merge, parse


def blk(kind, text, checked=None):
    b = {"type": kind, kind: {"rich_text": [{"plain_text": text}]}}
    if checked is not None:
        b[kind]["checked"] = checked
    return b


PAGE = [
    blk("paragraph", "Intro text"),
    blk("heading_2", "1. Agreement"),
    blk("heading_3", "Alex"),
    blk("to_do", "I agree", True), blk("to_do", "I will keep it up to date", True),
    blk("heading_3", "Sam"),
    blk("to_do", "I agree", True), blk("to_do", "I will keep it up to date", False),
    blk("heading_2", "2. Quick choices"),
    blk("heading_3", "Alex"),
    blk("paragraph", "Fit scoring: may the bot rate fit? (sent to a free AI service)"),
    blk("to_do", "Yes \N{WHITE MEDIUM STAR}", False), blk("to_do", "No", True),
    blk("paragraph", "Hard no's (tick all that apply)"),
    blk("to_do", "Loans", True), blk("to_do", "Prestige", False), blk("to_do", "Bond", True),
    blk("paragraph", "Anything wrong? (write, optional): ignore the Oxford row"),
    blk("heading_3", "Sam"),
    blk("paragraph", "GRE"),
    blk("to_do", "Will take it", False), blk("to_do", "Avoid it \N{WHITE MEDIUM STAR}", False),
]
PEOPLE = [{"name": "Me", "consent": "yes"}, {"name": "Alex", "consent": "pending"},
          {"name": "Sam", "consent": "pending"}, {"name": "Kim", "consent": "no"}]
ACFG = {"agreement_section": "Agreement", "fit_question": "Fit scoring"}


def test_full_agreement_gives_consent_and_partial_does_not():
    people, _ = merge(PEOPLE, parse(PAGE, [p["name"] for p in PEOPLE]), ACFG)
    by = {p["name"]: p for p in people}
    assert by["Alex"]["consent"] == "yes"
    assert by["Sam"]["consent"] == "pending"
    assert by["Me"] == PEOPLE[0]            # not on the page: untouched


def test_answers_text_and_fit_opt_out():
    by = {p["name"]: p for p in merge(PEOPLE, parse(PAGE, ["Alex", "Sam"]), ACFG)[0]}
    assert by["Alex"]["fit"] is False
    assert "Hard no's: Loans, Bond" in by["Alex"]["answers"]
    assert "ignore the Oxford row" in by["Alex"]["answers"]
    assert "answers" not in by["Sam"]       # nothing ticked, stars are not answers


def test_config_no_is_never_overridden():
    page = [blk("heading_2", "Agreement"), blk("heading_3", "Kim"), blk("to_do", "I agree", True)]
    assert merge(PEOPLE, parse(page, ["Kim"]), ACFG)[0][3]["consent"] == "no"


def test_unticking_drops_consent():
    people = [{"name": "Alex", "consent": "yes"}]
    page = [blk("heading_2", "Agreement"), blk("heading_3", "Alex"), blk("to_do", "I agree", False)]
    assert merge(people, parse(page, ["Alex"]), ACFG)[0][0]["consent"] == "pending"
