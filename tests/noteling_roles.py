"""How Noteling 0.10.5-0.10.14 matches --role, copied for faithful test fakes (not a test module).
Noteling 0.10.15 also accepts kind words for --role (HeadlessRead.swift roleFits, #180); we never send them, and roleFits
tries roleAgrees first, so the AX roles we send match exactly as below.

Source (read-only, github.com/noteling/noteling at v0.10.5, v0.10.10, v0.10.14; byte-identical in all three):
- PageReader.swift `kinds` (v0.10.14 :122-128): the AX roles Noteling lists and the kind word it reports.
- Notes.swift:117-120 `roleAgrees`: role == r || (role == "AXStaticText" && PageWalk.atomic.contains(r)).
- HeadlessRead.swift:77-83 `find` and HeadlessClick.swift:76-80 `exact` keep an element only if the asked --role
  agrees with the element's AX role. The kind word is never compared.
"""

KINDS = {
    "AXButton": "button", "AXLink": "link", "AXTextField": "text field", "AXTextArea": "text area",
    "AXSearchField": "search field", "AXCheckBox": "checkbox", "AXRadioButton": "radio button",
    "AXPopUpButton": "pop-up button", "AXComboBox": "combo box", "AXMenuButton": "menu button",
    "AXMenuItem": "menu item", "AXDisclosureTriangle": "disclosure", "AXSlider": "slider",
    "AXHeading": "heading", "AXStaticText": "text", "AXImage": "image", "AXTab": "tab",
}
# Kinds Noteling sets from a subrole (the role stays the base role): AXTabButton, AXSwitch, AXSearchField,
# AXSecureTextField.
SUBROLE_KINDS = ("tab", "switch", "search field", "password field")
ATOMIC = {"AXButton", "AXLink", "AXHeading", "AXMenuItem", "AXCheckBox", "AXRadioButton", "AXPopUpButton",
          "AXMenuButton", "AXTab", "AXDisclosureTriangle"}


def role_agrees(asked, have):
    return asked == have or (asked == "AXStaticText" and have in ATOMIC)


def answer(args, report):
    """What Noteling would answer instead of `report` when args carry --role: hits whose AX role doesn't agree are
    dropped; with none left the answer is not found (exit 1). Without --role, `report` unchanged."""
    if "--role" not in args or not isinstance(report, dict) or not isinstance(report.get("find"), dict):
        return report
    asked = args[args.index("--role") + 1]
    found = dict(report["find"])
    hits = [h for h in found.get("hits") or [] if role_agrees(asked, h.get("role"))]
    if len(hits) == len(found.get("hits") or []):
        return report
    out = dict(report)
    found.update(hits=hits, count=len(hits), unique=len(hits) == 1, match=found.get("match") if hits else "none")
    out["find"] = found
    if not hits:
        out.update(ok=False, exit=1)
        for key in ("page_token", "hit_token"):
            out.pop(key, None)
    return out


# Exit 3 in 0.10.15 (tag v0.10.15 = d185551b, noteling #181): HeadlessRead.swift report() :120-126, with no page and
# Accessibility trusted, sets reason = seen == nil ? "no_browser_window" : "page_not_read", bundle = seen?.bundle,
# heldNow = seen?.heldNow. JSON leaves nil fields out (NoPageReasonTests), so bundle/heldNow appear only with
# page_not_read, and bundle can be missing (an Optional). Noteling 0.10.14 and older send none of the three.
NO_PAGE_ERROR = "No browser window with a page was found."


def exit3(seen=None, bundle="com.google.Chrome", held_now=True):
    """Noteling 0.10.15's exit-3 report: seen=False -> no_browser_window; seen=True -> page_not_read with bundle
    (None leaves it out) and heldNow. seen=None -> the 0.10.14 shape, no reason at all."""
    report = {"ok": False, "exit": 3, "error": NO_PAGE_ERROR}
    if seen is None:
        return report
    report["reason"] = "page_not_read" if seen else "no_browser_window"
    if seen:
        if bundle is not None:
            report["bundle"] = bundle
        report["heldNow"] = held_now
    return report
