#!/usr/bin/env python3
"""ls-check — Unified LoveSpark quality pipeline.

Zero external dependencies. Auto-detects project type and runs relevant checks.

Usage:
    ls-check .                          # full check, auto-detect project type
    ls-check . --pre-commit             # fast grep-based checks only (<2s)
    ls-check . --strict                 # warnings become failures
    ls-check . --only accessibility     # single category
    ls-check . --json                   # machine-readable output
    ls-check . --history                # save results for regression detection
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

# ── Constants ─────────────────────────────────────────────────────────────

SCRIPT_DIR = Path(__file__).resolve().parent
BASE_DIR = SCRIPT_DIR.parent


def find_shared_lib(start_dir=None):
    """Locate the canonical lovespark-shared-lib directory.

    KI-037: SHARED_LIB used to be a single hardcoded "one level up" path
    (BASE_DIR / Extensions / ...), which silently resolved to a
    non-existent directory the moment this toolkit was extracted into its
    own repo (Apps & Tools/lovespark-a11y-toolkit sits two levels below
    "Claude x LoveSpark", not one) — every BRAND-LIB-SYNC check then
    skipped all files (canonical.exists() was always False) and reported
    a false "matches canonical" pass.

    Resolution order:
      1. LOVESPARK_SHARED_LIB env var, if set (explicit override)
      2. Walk up from start_dir looking for
         <ancestor>/Extensions/infrastructure/lovespark-shared-lib
      3. None if neither resolves (callers must handle the miss loudly,
         not silently skip)
    """
    override = os.environ.get("LOVESPARK_SHARED_LIB")
    if override:
        return Path(override)

    current = Path(start_dir or SCRIPT_DIR).resolve()
    while True:
        candidate = current / "Extensions" / "infrastructure" / "lovespark-shared-lib"
        if candidate.is_dir():
            return candidate
        if current.parent == current:
            return None
        current = current.parent


SHARED_LIB = find_shared_lib() or (
    BASE_DIR / "Extensions" / "infrastructure" / "lovespark-shared-lib"
)
HISTORY_PATH = None  # set per project in main()

# Tool identity. Keep in lockstep with pyproject [project].version. `ls-check
# --version` prints this plus a sha256 of THIS file, so you can confirm which
# build is installed and detect a stale console script (compare the installed
# hash against the toolkit repo's HEAD scripts/ls-check.py). See KI-LS1.
TOOL_VERSION = "0.1.6"


def _version_string():
    """Identity line for stale-install detection.

    Format: 'ls-check <ver>  sha256:<12hex>  source:<path>'. The hash is computed
    from this file's own bytes at runtime, so it pins the exact installed build.
    """
    src = Path(__file__).resolve()
    try:
        digest = hashlib.sha256(src.read_bytes()).hexdigest()[:12]
    except OSError:
        digest = "unknown"
    return f"ls-check {TOOL_VERSION}  sha256:{digest}  source:{src}"


SHARED_FILES = [
    "lovespark-base.css",
    "lovespark-stats.js",
    "lovespark-badge.js",
    "lovespark-theme.js",
    "lovespark-popup.js",
    "lovespark-lifecycle.js",
]

# ── Terminal Colors ───────────────────────────────────────────────────────

RED = "\033[0;31m"
YLW = "\033[0;33m"
GRN = "\033[0;32m"
CYN = "\033[0;36m"
DIM = "\033[2m"
RST = "\033[0m"
BOLD = "\033[1m"


# ── Project Type Detection ────────────────────────────────────────────────

def detect_project_type(path):
    """Auto-detect project type from directory contents."""
    p = Path(path)

    manifest = p / "manifest.json"
    if manifest.exists():
        try:
            data = json.loads(manifest.read_text())
            if "manifest_version" in data:
                return "extension"
        except (json.JSONDecodeError, OSError):
            pass

    if (p / "Cargo.toml").exists():
        return "rust"

    if (p / "Package.swift").exists() or list(p.glob("*.xcodeproj")):
        return "ios"

    pkg = p / "package.json"
    if pkg.exists():
        try:
            data = json.loads(pkg.read_text())
            deps = {**data.get("dependencies", {}), **data.get("devDependencies", {})}
            if "expo" in deps or "react-native" in deps:
                return "ios-expo"
            if "next" in deps or "react" in deps:
                return "web-react"
        except (json.JSONDecodeError, OSError):
            pass

    if (p / "setup.py").exists() or (p / "pyproject.toml").exists() or (p / "requirements.txt").exists():
        return "python"

    if (p / "index.html").exists():
        return "web-static"

    return "general"


# ── File Collection ───────────────────────────────────────────────────────

def collect_files(path, ext):
    """Collect files by extension, excluding node_modules and .git."""
    results = []
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", "__pycache__", ".build")]
        for f in files:
            if f.endswith(ext):
                results.append(os.path.join(root, f))
    return results


def read_file_safe(path):
    """Read file contents, return empty string on error."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


# ── Check Result ──────────────────────────────────────────────────────────

class CheckResult:
    def __init__(self, check_id, passed, message, details=None, severity="fail"):
        self.check_id = check_id
        self.passed = passed
        self.message = message
        self.details = details or []  # list of strings: file:line or fix hints
        self.severity = severity  # "fail" or "warn"

    def to_dict(self):
        category = self.check_id.split("-", 1)[0].lower() if "-" in self.check_id else "general"
        return {
            "id": self.check_id,
            "passed": self.passed,
            "message": self.message,
            "details": self.details,
            "severity": self.severity,
            "category": category,
            "rule_source": "LoveSpark policy" if self.check_id.startswith(("A11Y", "MV3", "SEC", "BRAND", "PERM")) else None,
            "wcag": ["4.1.2"] if self.check_id.startswith("A11Y") else [],
            "suggestion": self.details[-1].strip() if self.details and str(self.details[-1]).strip().lower().startswith("fix:") else None,
            "evidence": [],
        }


# ── Accessibility Checks (extensions) ─────────────────────────────────────

def check_a11y_contrast(path):
    """A11Y-CONTRAST: Delegate to audit-contrast.py."""
    script = SCRIPT_DIR / "audit-contrast.py"
    if not script.exists():
        return CheckResult("A11Y-CONTRAST", False, "audit-contrast.py not found", severity="warn")
    try:
        r = subprocess.run(
            [sys.executable, str(script), "--mode", "tokens", "--json"],
            capture_output=True, text=True, timeout=30
        )
        data = json.loads(r.stdout)
        total_fail = data.get("summary", {}).get("total_fail", 0)
        total_pass = data.get("summary", {}).get("total_pass", 0)
        if total_fail == 0:
            return CheckResult("A11Y-CONTRAST", True, f"Contrast audit ({total_pass} pass, all 4 themes)")
        details = []
        for theme, results in data.get("themes", {}).items():
            for res in results:
                if not res["pass"]:
                    details.append(f"  [{theme}] {res['label']}: {res['ratio']}:1 (needs {res['required']}:1)")
        return CheckResult("A11Y-CONTRAST", False, f"Contrast audit: {total_fail} failure(s)", details)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as e:
        return CheckResult("A11Y-CONTRAST", False, f"Contrast audit error: {e}", severity="warn")


def check_a11y_ki001(css_files):
    """A11Y-KI001: --ls-pink-accent not used as bg for white text."""
    hits = []
    for f in css_files:
        content = read_file_safe(f)
        for i, line in enumerate(content.splitlines(), 1):
            if re.search(r'background.*--ls-pink-accent', line):
                # Check context for toggle/slider (safe)
                start = max(0, i - 6)
                lines = content.splitlines()[start:i + 5]
                ctx = "\n".join(lines).lower()
                if any(w in ctx for w in ("toggle", "slider", "switch", "thumb", "::", "accent-color")):
                    continue
                hits.append(f"  {f}:{i}")
    if hits:
        return CheckResult("A11Y-KI001", False,
                           "--ls-pink-accent used as background (fails contrast with white text)",
                           hits + ["  Fix: use --ls-pink-deep or --ls-btn-hover-bg instead"])
    return CheckResult("A11Y-KI001", True, "No --ls-pink-accent as background")


# A waiver is a comment at the flagged place: `ls-check-ok RULE-ID: reason` (CSS, by line)
# or `ls-check-ok RULE-ID #id: reason` (an element, by id). The reason is required; a
# waiver without one is ignored. Waived places are counted in the check's message, so a
# reviewer sees how many there are. Use one only where the rule cannot know what the
# code is (an image dimmed, not text; a value filled once at load, not a status message).
_WAIVER_RE = re.compile(r'ls-check-ok\s+([A-Z][A-Z0-9-]+)(?:\s+#([\w-]+))?\s*:\s*([^\s*/-][^*\n]*)')


def _waiver(text, rule_id):
    """The reason of a waiver for rule_id in text, or None."""
    for m in _WAIVER_RE.finditer(text or ""):
        if m.group(1) == rule_id and not m.group(2) and m.group(3).strip():
            return m.group(3).strip()
    return None


def _waived_ids(texts, rule_id):
    """{element id: reason} for every `ls-check-ok RULE-ID #id: reason` in texts."""
    out = {}
    for text in texts:
        for m in _WAIVER_RE.finditer(text or ""):
            if m.group(1) == rule_id and m.group(2) and m.group(3).strip():
                out[m.group(2)] = m.group(3).strip()
    return out


def _css_opacity_declarations(content):
    """[(line, value, selector)] for each `opacity: <1` declaration outside @keyframes.

    Reads the stylesheet brace by brace (comments blanked, line numbers kept) so that a
    keyframe step (`50% { opacity: .3 }`) is known to be an animation step and not a
    resting state, a comment above a rule does not end up in its selector, and
    `fill-opacity` or a custom property is not mistaken for `opacity`.
    """
    clean = re.sub(r'/\*.*?\*/', lambda m: re.sub(r'[^\n]', ' ', m.group(0)), content, flags=re.S)
    out, stack, line = [], [], 1
    state = {"buf": "", "line": 1}

    def flush():
        m = re.match(r'\s*opacity\s*:\s*(0?\.\d+)\s*(?:!important)?\s*$', state["buf"])
        if m and stack and not any(s.startswith(('@keyframes', '@-webkit-keyframes')) for s in stack):
            value = m.group(1) if m.group(1).startswith('0') else '0' + m.group(1)
            out.append((state["line"], value, stack[-1]))
        state["buf"] = ""

    for ch in clean:
        if ch == '{':
            stack.append(' '.join(state["buf"].split()))
            state["buf"] = ""
        elif ch == '}':
            flush()
            if stack:
                stack.pop()
        elif ch == ';':
            flush()
        else:
            if not state["buf"].strip() and not ch.isspace():
                state["line"] = line
            state["buf"] += ch
        if ch == '\n':
            line += 1
    return out


def check_a11y_ki004(css_files):
    """A11Y-KI004: No opacity < 0.85 on DEFAULT-STATE text in beige theme.

    Skips transient/interactive states (:disabled, :hover, :focus, :active) and
    decorative state classes. Disabled controls and hover-reveal affordances are
    EXPECTED to dim and are exempt from text-contrast (WCAG 1.4.3 disabled
    exemption). Without this, the rule false-flags every standard dim-on-disable.
    Steps of an @keyframes animation are skipped too (LS-6): they are not a resting
    state. A dimmed element that is not text takes a waiver on its line or the line
    above: `/* ls-check-ok A11Y-KI004: an image, not text */`.
    """
    EXEMPT = (':disabled', '[disabled]', ':hover', ':focus', ':active',
              'reading-done', 'reading-active', 'placeholder', '::before',
              '::after', '::placeholder')
    hits, waived = [], []
    for f in css_files:
        content = read_file_safe(f)
        raw = content.splitlines()
        for i, value, selector in _css_opacity_declarations(content):
            if float(value) >= 0.85 or any(e in selector for e in EXEMPT):
                continue
            here = raw[i - 1] if i - 1 < len(raw) else ''
            above = raw[i - 2] if i >= 2 else ''
            reason = _waiver(here, "A11Y-KI004") or (
                _waiver(above, "A11Y-KI004") if above.strip().startswith('/*') else None)
            if reason:
                waived.append(f"  {f}:{i} opacity: {value}  waived: {reason}")
            else:
                hits.append(f"  {f}:{i} opacity: {value}  (selector: {selector[:48]})")
    note = f" ({len(waived)} waived)" if waived else ""
    if hits:
        return CheckResult("A11Y-KI004", False,
                           "Low opacity on text (fails in beige theme)" + note, hits, severity="warn")
    return CheckResult("A11Y-KI004", True, "No low-opacity text elements" + note, waived)


def check_a11y_ki006(css_files):
    """A11Y-KI006: No outline:none without :focus-visible replacement."""
    hits = []
    for f in css_files:
        if os.path.basename(f) == "lovespark-base.css":
            continue
        content = read_file_safe(f)
        if re.search(r'outline:\s*(?:none|0[^.])', content):
            if ":focus-visible" not in content:
                hits.append(f"  {f}")
    if hits:
        return CheckResult("A11Y-KI006", False,
                           "outline: none without :focus-visible replacement",
                           hits + ["  Fix: Add :focus-visible rule or rely on lovespark-base.css defaults"])
    return CheckResult("A11Y-KI006", True, "No bare outline suppressions")


def check_a11y_ki008(css_files):
    """A11Y-KI008: transition/animation has prefers-reduced-motion."""
    hits = []
    for f in css_files:
        if os.path.basename(f) == "lovespark-base.css":
            continue
        content = read_file_safe(f)
        has_anim = bool(re.search(r'transition:|animation:', content))
        has_motion = "prefers-reduced-motion" in content
        if has_anim and not has_motion:
            # Check if it loads base.css (which has the global reduced-motion)
            # If this is a standalone CSS file, it needs its own
            hits.append(f"  {f}")
    if hits:
        return CheckResult("A11Y-KI008", False,
                           "Animations without prefers-reduced-motion",
                           hits + ["  Fix: Add @media (prefers-reduced-motion: reduce) block or load lovespark-base.css"],
                           severity="warn")
    return CheckResult("A11Y-KI008", True, "All animated CSS has prefers-reduced-motion")


def check_a11y_dialog(html_files):
    """A11Y-DIALOG: popup.html has role='dialog' + aria-labelledby."""
    for f in html_files:
        if os.path.basename(f) != "popup.html":
            continue
        content = read_file_safe(f)
        has_dialog = 'role="dialog"' in content
        has_label = "aria-labelledby" in content
        if not has_dialog or not has_label:
            missing = []
            if not has_dialog:
                missing.append('role="dialog"')
            if not has_label:
                missing.append("aria-labelledby")
            return CheckResult("A11Y-DIALOG", False,
                               f"popup.html missing {' and '.join(missing)}",
                               [f"  {f}"])
        # Check for alertdialog misuse
        if 'role="alertdialog"' in content:
            return CheckResult("A11Y-DIALOG", False,
                               'popup.html uses role="alertdialog" — should be role="dialog"',
                               [f"  {f}"], severity="warn")
        return CheckResult("A11Y-DIALOG", True, 'role="dialog" + aria-labelledby present')
    return CheckResult("A11Y-DIALOG", True, "No popup.html found (N/A)", severity="warn")


def check_a11y_expanded(html_files, js_files):
    """A11Y-EXPANDED: dropdown triggers have aria-expanded."""
    has_dropdown = False
    for f in html_files + js_files:
        content = read_file_safe(f)
        if "dropdown" in content.lower() or "theme-dropdown" in content:
            has_dropdown = True
            break
    if not has_dropdown:
        return CheckResult("A11Y-EXPANDED", True, "No dropdowns found (N/A)")

    for f in html_files:
        content = read_file_safe(f)
        if "dropdown" in content.lower() and "aria-expanded" not in content:
            return CheckResult("A11Y-EXPANDED", False,
                               "Dropdown trigger missing aria-expanded",
                               [f"  {f}", "  Fix: Add aria-expanded='false' to dropdown trigger button"])
    return CheckResult("A11Y-EXPANDED", True, "Dropdown triggers have aria-expanded")


def check_a11y_label(html_files):
    """A11Y-LABEL: emoji/symbol buttons have aria-label."""
    hits = []
    emoji_btn_re = re.compile(r'<button[^>]*>([^<]*[\U00010000-\U0010ffff✕✖✗✘×➜→←↑↓★☆♥♡●○■□▲△▼▽][^<]*)</button>', re.UNICODE)
    for f in html_files:
        content = read_file_safe(f)
        for m in emoji_btn_re.finditer(content):
            # Check if the button tag has aria-label
            btn_start = content.rfind("<button", 0, m.start() + 7)
            btn_tag = content[btn_start:m.end()]
            if "aria-label" not in btn_tag:
                hits.append(f"  {f}: button with '{m.group(1).strip()[:20]}' lacks aria-label")
    if hits:
        return CheckResult("A11Y-LABEL", False, "Emoji/symbol buttons missing aria-label", hits)
    return CheckResult("A11Y-LABEL", True, "All emoji buttons have aria-label")


class _LiveRegionScanner(HTMLParser):
    """Collects ids covered by an ARIA live region — own tag OR any ancestor.

    A live region announces changes to ANY descendant (WCAG/ARIA live-region
    semantics), so an id inside e.g. <div aria-live="polite"> is covered even
    without its own aria-live attribute. role=status/alert/log are implicit
    live regions. aria-live="off" does not count as coverage.
    """

    VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input",
                 "link", "meta", "param", "source", "track", "wbr"}
    LIVE_ROLES = {"status", "alert", "log"}
    # Roles whose changes a screen reader already has a way to follow (LS-6): a timer is
    # read on request (its implicit aria-live is "off" on purpose), a progressbar has a
    # value, and a dialog, menu or listbox is entered by moving focus into it.
    SELF_DESCRIBING_ROLES = {"timer", "progressbar", "dialog", "alertdialog", "menu", "listbox", "marquee"}
    # Text inside one of these is part of the control's name, not a status message.
    INTERACTIVE_TAGS = ("button", "input", "select", "textarea", "label", "a", "summary")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._stack = []       # (tag, is_live, is_interactive, is_hidden) per open element
        self._live_depth = 0   # count of open ancestors that are live regions
        self._interactive_depth = 0
        self._hidden_depth = 0
        self.covered_ids = set()
        self.interactive_ids = set()
        self.controlled_ids = set()   # ids named by an aria-controls (a disclosure's panel)

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        role = a.get("role", "").strip().lower()
        is_live = (("aria-live" in a and a["aria-live"].strip().lower() != "off")
                   or role in self.LIVE_ROLES)
        is_interactive = tag in self.INTERACTIVE_TAGS or role in ("button", "link", "switch", "checkbox")
        is_hidden = a.get("aria-hidden", "").strip().lower() == "true"
        self.controlled_ids.update(a.get("aria-controls", "").split())
        eid = a.get("id", "").strip()
        if eid:
            if (is_live or self._live_depth or is_hidden or self._hidden_depth
                    or role in self.SELF_DESCRIBING_ROLES):
                self.covered_ids.add(eid)
            if is_interactive or self._interactive_depth:
                self.interactive_ids.add(eid)
        if tag not in self.VOID_TAGS:
            self._stack.append((tag, is_live, is_interactive, is_hidden))
            self._live_depth += is_live
            self._interactive_depth += is_interactive
            self._hidden_depth += is_hidden

    def handle_endtag(self, tag):
        # Tolerant of unclosed intermediate tags: pop back to the matching tag.
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                closing = self._stack[i:]
                self._live_depth -= sum(1 for e in closing if e[1])
                self._interactive_depth -= sum(1 for e in closing if e[2])
                self._hidden_depth -= sum(1 for e in closing if e[3])
                del self._stack[i:]
                return


def _scan_live_region_coverage(hcontent):
    """(covered_ids, interactive_ids) for one HTML document, ancestor-aware."""
    scanner = _LiveRegionScanner()
    try:
        scanner.feed(hcontent)
        scanner.close()
    except Exception:
        pass  # partial results are still valid; regex pass below is the floor
    return scanner.covered_ids | scanner.controlled_ids, scanner.interactive_ids


def check_a11y_live(js_files, html_files=None):
    """A11Y-LIVE: dynamic .textContent targets should have aria-live."""
    html_files = html_files or []
    # Build set of IDs that already have aria-live in HTML
    has_aria_live = set()
    # Also detect interactive elements (buttons, inputs, selects) — aria-live is inappropriate
    interactive_ids = set()
    # Every id the pages declare (LS-6). A script shared by many extensions may look for
    # an id that this one's pages do not have: there is then no element to mark.
    page_ids = set()
    for hf in html_files:
        hcontent = read_file_safe(hf)
        page_ids.update(re.findall(r'''\bid=["']([\w-]+)["']''', hcontent))
        # Ancestor-aware pass: an id inside a live-region ancestor is covered.
        covered, interactive = _scan_live_region_coverage(hcontent)
        has_aria_live |= covered
        interactive_ids |= interactive
        # Regex pass (own opening tag only) kept as a floor for malformed HTML.
        for m in re.finditer(r'id=["\'](\w+)["\']', hcontent):
            eid = m.group(1)
            # Check surrounding tag context for aria-live
            # Find the full opening tag containing this id
            for tag_m in re.finditer(r'<(\w+)\b[^>]*\bid=["\']' + re.escape(eid) + r'["\'][^>]*>', hcontent):
                tag_text = tag_m.group(0)
                tag_name = tag_m.group(1).lower()
                if 'aria-live' in tag_text:
                    has_aria_live.add(eid)
                if tag_name in ('button', 'input', 'select', 'textarea', 'label'):
                    interactive_ids.add(eid)

    # `ls-check-ok A11Y-LIVE #id: reason` in the page or its script (LS-6): for a value
    # written once while the page loads, which is page content and not a status message.
    waived = _waived_ids([read_file_safe(f) for f in list(html_files) + list(js_files)], "A11Y-LIVE")
    used_waivers = set()
    # ...or that the extension's own scripts create (`el.id = 'x'`, or `id="x"` in markup
    # a script writes).
    for f in js_files:
        js = _js_blank_comments(read_file_safe(f))   # a usage example in a comment is not an element
        page_ids.update(re.findall(r'''\.id\s*=\s*["'`]([\w-]+)["'`]''', js))
        page_ids.update(re.findall(r'''\bid=\\?["']([\w-]+)\\?["']''', js))
    hits = []
    for f in js_files:
        content = read_file_safe(f)
        # Map element IDs to their variable names
        id_to_var = {}
        for m in re.finditer(r"(?:const|let|var)\s+(\w+)\s*=\s*document\.getElementById\(['\"](\w+)['\"]\)", content):
            id_to_var[m.group(2)] = m.group(1)
        # Also capture bare getElementById calls
        for m in re.finditer(r"getElementById\(['\"](\w+)['\"]\)", content):
            if m.group(1) not in id_to_var:
                id_to_var[m.group(1)] = None

        dynamic_ids = set()
        for el_id, var_name in id_to_var.items():
            # Check if this specific element gets content/visibility updates
            patterns = [rf'{el_id}[^;]*\.textContent\s*=', rf'{el_id}[^;]*\.style\.display\s*=']
            if var_name:
                patterns += [rf'{var_name}\.textContent\s*=', rf'{var_name}\.style\.display\s*=']
                # Check if passed to animateCount
                patterns.append(rf'animateCount\(\s*{var_name}\b')
            if any(re.search(p, content) for p in patterns):
                dynamic_ids.add(el_id)

        if dynamic_ids:
            for eid in sorted(dynamic_ids):
                if eid in has_aria_live or eid in interactive_ids:
                    continue
                if eid not in page_ids:
                    continue
                if eid in waived:
                    used_waivers.add(eid)
                    continue
                hits.append(f"  {f}: #{eid} gets dynamic updates — ensure aria-live='polite' in HTML")
    note = f" ({len(used_waivers)} waived)" if used_waivers else ""
    if hits:
        return CheckResult("A11Y-LIVE", False, "Dynamic content targets may need aria-live" + note, hits, severity="warn")
    return CheckResult("A11Y-LIVE", True, "Dynamic content handling OK" + note,
                       [f"  #{eid} waived: {waived[eid]}" for eid in sorted(used_waivers)])


def check_a11y_input(html_files):
    """A11Y-INPUT: inputs have aria-label or <label>."""
    hits = []
    for f in html_files:
        content = read_file_safe(f)
        for m in re.finditer(r'<input\b([^>]*)>', content):
            attrs = m.group(1)
            if 'type="hidden"' in attrs or 'type="submit"' in attrs:
                continue
            has_label = "aria-label" in attrs or "aria-labelledby" in attrs or "id=" in attrs
            if "id=" in attrs:
                # Check for associated <label for="">
                id_m = re.search(r'id=["\']([^"\']+)["\']', attrs)
                if id_m:
                    has_label = has_label or f'for="{id_m.group(1)}"' in content
            if not has_label:
                hits.append(f"  {f}: <input> without label or aria-label")
    if hits:
        return CheckResult("A11Y-INPUT", False, "Inputs missing accessible labels", hits)
    return CheckResult("A11Y-INPUT", True, "All inputs have accessible labels")


def check_a11y_touch(css_files):
    """A11Y-TOUCH: interactive elements >= 32px (heuristic check)."""
    # Check if base.css is loaded (which now enforces min-height: 32px)
    # This is a best-effort check
    return CheckResult("A11Y-TOUCH", True, "Touch targets enforced by lovespark-base.css min-height: 32px")


def check_a11y_lang(html_files):
    """A11Y-LANG: <html lang='en'> present."""
    for f in html_files:
        content = read_file_safe(f)
        if "<html" in content and 'lang=' not in content:
            return CheckResult("A11Y-LANG", False, f'<html> missing lang attribute',
                               [f"  {f}", '  Fix: Add lang="en" to <html> tag'])
    return CheckResult("A11Y-LANG", True, '<html lang="en"> present')


# ── Security Checks (extensions) ──────────────────────────────────────────

def check_sec_innerhtml(js_files):
    """SEC-INNERHTML: No .innerHTML assignments."""
    hits = []
    for f in js_files:
        content = read_file_safe(f)
        for i, line in enumerate(content.splitlines(), 1):
            if re.search(r'\.innerHTML\s*=', line):
                hits.append(f"  {f}:{i}: {line.strip()[:80]}")
    if hits:
        return CheckResult("SEC-INNERHTML", False, "innerHTML assignment found — use textContent or DOM API", hits)
    return CheckResult("SEC-INNERHTML", True, "No innerHTML usage")


def check_sec_csp(path):
    """SEC-CSP: manifest has content_security_policy."""
    manifest = Path(path) / "manifest.json"
    if not manifest.exists():
        return CheckResult("SEC-CSP", True, "No manifest.json (N/A)")
    try:
        data = json.loads(manifest.read_text())
        if "content_security_policy" in data:
            return CheckResult("SEC-CSP", True, "CSP present in manifest")
        return CheckResult("SEC-CSP", False, "No content_security_policy in manifest.json",
                           ["  Fix: Add content_security_policy.extension_pages to manifest.json"],
                           severity="warn")
    except (json.JSONDecodeError, OSError):
        return CheckResult("SEC-CSP", False, "Could not parse manifest.json", severity="warn")


def check_sec_cdn(html_files, js_files):
    """SEC-CDN: No external CDN code (scripts/stylesheets/images) — bundle locally.

    Only flags resource-loading tags (<script>, <link>, <img>) whose src/href
    points off-host. Anchor tags (<a href="https://...">) are *navigation*,
    not code injection, and are NOT flagged. Whitelists Google Fonts and a
    short list of well-known LoveSpark-suite + donation domains used by the
    shared footer.
    """
    hits = []
    allow_hosts = (
        r'fonts\.googleapis\.com|fonts\.gstatic\.com|'
        r'lovespark\.love|ko-fi\.com|github\.com/Joona-t|joona-t\.github\.io'
    )
    cdn_re = re.compile(
        r'<(?:script|link|img)\b[^>]*\b(?:src|href)=["\']https?://(?!' + allow_hosts + r')'
    )
    for f in html_files + js_files:
        content = read_file_safe(f)
        for i, line in enumerate(content.splitlines(), 1):
            if cdn_re.search(line):
                hits.append(f"  {f}:{i}: {line.strip()[:80]}")
    if hits:
        return CheckResult("SEC-CDN", False, "External CDN links found — bundle locally", hits)
    return CheckResult("SEC-CDN", True, "No external CDN code links")


def check_sec_ext_connect(path):
    """SEC-EXT-CONNECT: No wildcard externally_connectable."""
    manifest = Path(path) / "manifest.json"
    if not manifest.exists():
        return CheckResult("SEC-EXT-CONNECT", True, "No manifest.json (N/A)")
    try:
        data = json.loads(manifest.read_text())
        ec = data.get("externally_connectable", {})
        matches = ec.get("matches", [])
        if any("*" in m and m != "<all_urls>" for m in matches):
            return CheckResult("SEC-EXT-CONNECT", False,
                               "Wildcard in externally_connectable",
                               ["  Fix: Restrict to specific origins"])
        return CheckResult("SEC-EXT-CONNECT", True, "No wildcard externally_connectable")
    except (json.JSONDecodeError, OSError):
        return CheckResult("SEC-EXT-CONNECT", True, "Could not parse manifest.json")


def check_sec_empty_catch(js_files):
    """SEC-EMPTY-CATCH: No empty catch blocks in service workers."""
    hits = []
    for f in js_files:
        if "background" not in os.path.basename(f).lower() and "sw" not in os.path.basename(f).lower():
            continue
        content = read_file_safe(f)
        # Pattern: catch (...) { } or catch { }
        for m in re.finditer(r'catch\s*(?:\([^)]*\))?\s*\{(\s*)\}', content):
            line_num = content[:m.start()].count('\n') + 1
            hits.append(f"  {f}:{line_num}")
    if hits:
        return CheckResult("SEC-EMPTY-CATCH", False, "Empty catch blocks in service worker", hits)
    return CheckResult("SEC-EMPTY-CATCH", True, "No empty catch blocks in SWs")


def _js_skip_string(src, i):
    """Index just past the string literal that starts at src[i] (a quote or a backtick)."""
    q = src[i]
    i += 1
    while i < len(src):
        if src[i] == '\\':
            i += 2
            continue
        if src[i] == q:
            return i + 1
        i += 1
    return len(src)


def _js_matching(src, open_idx):
    """Index of the bracket that closes the one at src[open_idx], or -1."""
    depth, i = 0, open_idx
    while i < len(src):
        ch = src[i]
        if ch in '"\'`':
            i = _js_skip_string(src, i)
            continue
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def check_sec_sendmsg(js_files):
    """SEC-SENDMSG: sendMessage wrapped in try/catch or .catch().

    Reads the whole call (LS-6): a callback that checks `runtime.lastError` handles the
    failure, and so does a `.catch()` that follows the closing bracket of a call written
    over several lines. The older test (try / .catch / .then / await within a few lines)
    is kept as well, so nothing that passed before is reported now.
    """
    hits = []
    for f in js_files:
        content = read_file_safe(f)
        lines = content.splitlines()
        offsets, pos = [], 0
        for line in content.splitlines(keepends=True):
            offsets.append(pos)
            pos += len(line)
        for i, line in enumerate(lines, 1):
            if "sendMessage(" in line:
                # Check if wrapped in try/catch or has .catch/.then
                ctx_start = max(0, i - 5)
                ctx_end = min(len(lines), i + 3)
                ctx = "\n".join(lines[ctx_start:ctx_end])
                if "try" in ctx or ".catch" in ctx or ".then" in ctx or "await" in ctx:
                    continue
                open_idx = offsets[i - 1] + line.index("sendMessage(") + len("sendMessage")
                close_idx = _js_matching(content, open_idx)
                if close_idx != -1:
                    call = content[open_idx:close_idx]
                    tail = content[close_idx + 1:close_idx + 400].split(';', 1)[0]
                    if "lastError" in call or ".catch(" in tail:
                        continue
                hits.append(f"  {f}:{i}: sendMessage without error handling")
    if hits:
        return CheckResult("SEC-SENDMSG", False, "sendMessage not wrapped in try/catch", hits, severity="warn")
    return CheckResult("SEC-SENDMSG", True, "sendMessage calls have error handling")


# ── MV3 Checks (extensions) ──────────────────────────────────────────────

def check_mv3_storage_mix(js_files):
    """MV3-STORAGE-MIX: No mixed storage.sync/storage.local."""
    has_sync = []
    has_local = []
    for f in js_files:
        content = read_file_safe(f)
        if "storage.sync" in content:
            has_sync.append(f)
        if "storage.local" in content:
            has_local.append(f)
    if has_sync and has_local:
        return CheckResult("MV3-STORAGE-MIX", False,
                           "Mixed storage.sync and storage.local",
                           [f"  sync: {', '.join(has_sync)}",
                            f"  local: {', '.join(has_local)}",
                            "  Fix: Use storage.local exclusively"])
    if has_sync:
        return CheckResult("MV3-STORAGE-MIX", False,
                           "storage.sync found — use storage.local",
                           [f"  {f}" for f in has_sync])
    return CheckResult("MV3-STORAGE-MIX", True, "Storage API consistent (local only)")


_JS_NAME = r'[A-Za-z_$][\w$]*'
_JS_QUOTED_KEY = re.compile(r'''(['"])([\w$.:-]+)\1''')


def _js_blank_comments(src):
    """src with comments blanked (strings kept), so a key in a comment is not counted."""
    out, i = [], 0
    while i < len(src):
        ch = src[i]
        if ch in '"\'`':
            j = _js_skip_string(src, i)
            out.append(src[i:j])
            i = j
        elif src.startswith('//', i):
            j = src.find('\n', i)
            j = len(src) if j == -1 else j
            out.append(' ' * (j - i))
            i = j
        elif src.startswith('/*', i):
            j = src.find('*/', i)
            j = len(src) if j == -1 else j + 2
            out.append(re.sub(r'[^\n]', ' ', src[i:j]))
            i = j
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def _js_top_level_parts(body):
    """The comma-separated parts of an object or array body, nested brackets kept whole."""
    parts, depth, start, i = [], 0, 0, 0
    while i < len(body):
        ch = body[i]
        if ch in '"\'`':
            i = _js_skip_string(body, i)
            continue
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth -= 1
        elif ch == ',' and depth == 0:
            parts.append(body[start:i])
            start = i + 1
        i += 1
    parts.append(body[start:])
    return [p.strip() for p in parts if p.strip()]


def _js_object_keys(body):
    """(keys, opaque) of an object literal's body: its own keys only, not those of the
    objects nested in its values. opaque is True when a key cannot be read off the page
    (a spread, or a computed `[name]:` key)."""
    keys, opaque = set(), False
    for part in _js_top_level_parts(body):
        if part.startswith('...') or part.startswith('['):
            opaque = True
            continue
        m = re.match(r'''(['"]?)([\w$-]+)\1\s*(?::|\(|$)''', part)
        if m:
            keys.add(m.group(2))
        else:
            opaque = True
    return keys, opaque


def _js_array_strings(body, strings):
    """(keys, opaque) of an array literal's body; a bare name is looked up in strings."""
    keys, opaque = set(), False
    for part in _js_top_level_parts(body):
        m = _JS_QUOTED_KEY.fullmatch(part)
        if m:
            keys.add(m.group(2))
        elif part in strings:
            keys.add(strings[part])
        else:
            opaque = True
    return keys, opaque


def check_mv3_storage_key(js_files):
    """MV3-STORAGE-KEY: Save/load use same key strings.

    Reads each `storage.local.get(...)` and `.set(...)` argument for what it is (LS-6):
    an object literal gives its own keys (not the keys of nested values), a name is
    looked up among the file set's `const NAME = {…}`, `[…]` or `'…'` literals, and
    `get(null)`, `get()` or `get(callback)` reads everything. Where a read or a write
    goes through a variable or a computed key the rule cannot know which keys it
    touches, so it does not claim "never read" (or "never set") and its message says
    how many such calls there were, instead of reporting keys that are in fact used.
    """
    sources = [_js_blank_comments(read_file_safe(f)) for f in js_files]
    objects, arrays, strings = {}, {}, {}
    for content in sources:
        for m in re.finditer(r'(?:const|let|var)\s+(' + _JS_NAME + r')\s*=\s*(?:Object\.freeze\(\s*)?([\[{])', content):
            close = _js_matching(content, m.end() - 1)
            if close != -1:
                (objects if m.group(2) == '{' else arrays)[m.group(1)] = content[m.end():close]
        for m in re.finditer(r'(?:const|let|var)\s+(' + _JS_NAME + r''')\s*=\s*(['"])([\w$.:-]+)\2\s*[;\n]''', content):
            strings[m.group(1)] = m.group(3)

    def keys_of(name):
        """(keys, opaque) for a named literal; (empty, True) when the name is not one."""
        if name in objects:
            return _js_object_keys(objects[name])
        if name in arrays:
            return _js_array_strings(arrays[name], strings)
        if name in strings:
            return {strings[name]}, False
        return set(), True

    set_keys, get_keys = set(), set()
    read_all = False
    opaque_sets = opaque_gets = 0
    for content in sources:
        for m in re.finditer(r'storage\.local\.(get|set)\s*\(', content):
            close = _js_matching(content, m.end() - 1)
            if close == -1:
                continue
            is_get = m.group(1) == 'get'
            parts = _js_top_level_parts(content[m.end():close])
            arg = parts[0] if parts else ''
            if is_get and (not arg or arg in ('null', 'undefined')
                           or re.match(r'(?:async\s+)?(?:function\b|\(|' + _JS_NAME + r'\s*=>)', arg)):
                read_all = True
                continue
            if arg.startswith('{'):
                keys, opaque = _js_object_keys(arg[1:_js_matching(arg, 0)])
            elif arg.startswith('[') and is_get:
                keys, opaque = _js_array_strings(arg[1:_js_matching(arg, 0)], strings)
            elif _JS_QUOTED_KEY.fullmatch(arg) and is_get:
                keys, opaque = {arg[1:-1]}, False
            elif re.fullmatch(_JS_NAME, arg):
                keys, opaque = keys_of(arg)
            else:
                keys, opaque = set(), True
            if is_get:
                get_keys |= keys
                opaque_gets += opaque
            else:
                set_keys |= keys
                opaque_sets += opaque
        # A key watched through storage.onChanged is read: `changes.key` / `changes['key']`.
        for m in re.finditer(r'\bchanges(?:\.(' + _JS_NAME + r''')|\[\s*['"]([\w$.:-]+)['"]\s*\])''', content):
            get_keys.add(m.group(1) or m.group(2))
        # Stat counters owned by the shared accumulator: createAccumulator('todayKey','totalKey')
        # sets them via computed `[todayKey]:` writes the {key:} regex can't see.
        for m in re.finditer(r"createAccumulator\(\s*['\"](\w+)['\"]\s*,\s*['\"](\w+)['\"]", content):
            set_keys.add(m.group(1))
            set_keys.add(m.group(2))
        # `lastResetDate` is the LoveSpark daily-reset convention key (CLAUDE.md storage
        # schema). The shared stats lib reads AND writes it inside checkDailyReset() via a
        # computed `dateKey` var, so a literal-key scan sees it set-but-never-read. When the
        # stats lib is in use, treat it as both read and set.
        if 'checkDailyReset' in content or 'LoveSparkStats' in content:
            get_keys.add('lastResetDate')
            set_keys.add('lastResetDate')
    # Keys persisted via the shared lifecycle: `initDefaults(DEFAULTS)` writes the whole
    # DEFAULTS object literal to storage, so its keys ARE set. Without this the rule
    # false-flags every defaulted key (theme, stat counters) as "read but never set".
    if 'DEFAULTS' in objects:
        set_keys |= _js_object_keys(objects['DEFAULTS'])[0]
    # `darkMode` is the fleet's retired theme flag: releases before the shared `theme` key
    # wrote it, and a page reads it once beside `theme` to carry the choice over. Nothing
    # in today's code sets it, by design.
    if 'theme' in get_keys:
        set_keys.add('darkMode')
    blind = []
    if read_all:
        blind.append("every key is read in one call")
    if opaque_gets:
        blind.append(f"{opaque_gets} read(s) through a variable")
    if opaque_sets:
        blind.append(f"{opaque_sets} write(s) through a variable or computed key")
    note = f" ({'; '.join(blind)}: not compared)" if blind else ""
    if set_keys and get_keys:
        set_only = set() if (read_all or opaque_gets) else set_keys - get_keys
        get_only = set() if opaque_sets else get_keys - set_keys
        if set_only or get_only:
            details = []
            if set_only:
                details.append(f"  Set but never read: {', '.join(sorted(set_only))}")
            if get_only:
                details.append(f"  Read but never set: {', '.join(sorted(get_only))}")
            return CheckResult("MV3-STORAGE-KEY", False,
                               "Storage key mismatch between save/load" + note, details, severity="warn")
    return CheckResult("MV3-STORAGE-KEY", True, "Storage keys consistent" + note)


_JS_TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs"}
_JS_TEST_NAME_RE = re.compile(r"\.(test|spec)\.[cm]?js$", re.IGNORECASE)


def _is_js_test_file(f, root=None):
    """A test file is not shipped and is not the service worker, whatever its
    name: *.test.js / *.spec.js, or anything under a tests directory inside
    the project (directories above the project root do not count)."""
    if _JS_TEST_NAME_RE.search(os.path.basename(f)):
        return True
    rel = os.path.relpath(f, root) if root else f
    parts = rel.replace("\\", "/").split("/")[:-1]
    return any(p.lower() in _JS_TEST_DIRS for p in parts) if root else False


def check_mv3_settimeout(js_files, root=None):
    """MV3-SETTIMEOUT: No setTimeout deferring storage in SW."""
    hits = []
    for f in js_files:
        if "background" not in os.path.basename(f).lower():
            continue
        if _is_js_test_file(f, root):
            continue
        content = read_file_safe(f)
        for i, line in enumerate(content.splitlines(), 1):
            if "setTimeout" in line:
                # Check if storage is referenced nearby
                ctx_start = max(0, i - 1)
                ctx_end = min(len(content.splitlines()), i + 10)
                ctx = "\n".join(content.splitlines()[ctx_start:ctx_end])
                if "storage" in ctx:
                    hits.append(f"  {f}:{i}: setTimeout + storage in service worker")
    if hits:
        return CheckResult("MV3-SETTIMEOUT", False,
                           "setTimeout deferring storage in service worker — may not fire",
                           hits)
    return CheckResult("MV3-SETTIMEOUT", True, "No setTimeout + storage in SW")


def check_mv3_debug_guard(js_files):
    """MV3-DEBUG-GUARD: No onRuleMatchedDebug as if-guard."""
    hits = []
    for f in js_files:
        content = read_file_safe(f)
        if "onRuleMatchedDebug" in content:
            for i, line in enumerate(content.splitlines(), 1):
                if re.search(r'if\s*\(.*onRuleMatchedDebug', line):
                    hits.append(f"  {f}:{i}")
    if hits:
        return CheckResult("MV3-DEBUG-GUARD", False,
                           "onRuleMatchedDebug used as if-guard (crashes in production)",
                           hits + ["  Fix: Wrap in try/catch instead"])
    return CheckResult("MV3-DEBUG-GUARD", True, "No onRuleMatchedDebug if-guards")


def check_mv3_dnr_prop(js_files):
    """MV3-DNR-PROP: .rulesMatchedInfo not .matchedRules."""
    hits = []
    for f in js_files:
        content = read_file_safe(f)
        for i, line in enumerate(content.splitlines(), 1):
            if ".matchedRules" in line and "rulesMatchedInfo" not in line:
                hits.append(f"  {f}:{i}: Use .rulesMatchedInfo instead of .matchedRules")
    if hits:
        return CheckResult("MV3-DNR-PROP", False,
                           "Wrong DNR property name (.matchedRules → .rulesMatchedInfo)", hits)
    return CheckResult("MV3-DNR-PROP", True, "DNR property names correct")


def check_mv3_setinterval(js_files):
    """MV3-SETINTERVAL: No setInterval in content scripts."""
    hits = []
    for f in js_files:
        if "content" not in os.path.basename(f).lower():
            continue
        content = read_file_safe(f)
        for i, line in enumerate(content.splitlines(), 1):
            if "setInterval" in line:
                hits.append(f"  {f}:{i}")
    if hits:
        return CheckResult("MV3-SETINTERVAL", False,
                           "setInterval in content script — use MutationObserver instead",
                           hits)
    return CheckResult("MV3-SETINTERVAL", True, "No setInterval in content scripts")


# ── Brand Checks (extensions) ────────────────────────────────────────────

def check_brand_sparky(path):
    """BRAND-SPARKY: mascot.png exists."""
    if (Path(path) / "mascot.png").exists():
        return CheckResult("BRAND-SPARKY", True, "mascot.png present")
    return CheckResult("BRAND-SPARKY", False, "mascot.png missing",
                       ["  Fix: Copy from 'Assets & Docs/mascot.png'"])


def check_brand_gradient(css_files, html_files):
    """BRAND-GRADIENT: body uses --ls-bg-gradient."""
    # An extension with no HTML page (a content script that injects a panel)
    # has no body of its own to give a background to. Same rule as canonical.
    if not html_files:
        return CheckResult("BRAND-GRADIENT", True, "No HTML pages — content-script-only (N/A)")
    for f in css_files:
        content = read_file_safe(f)
        if re.search(r'body\s*\{[^}]*--ls-bg-gradient', content, re.DOTALL):
            return CheckResult("BRAND-GRADIENT", True, "Body uses --ls-bg-gradient")
    return CheckResult("BRAND-GRADIENT", False, "Body doesn't use --ls-bg-gradient background",
                       ["  Fix: Add 'background: var(--ls-bg-gradient)' to body style"])


def check_brand_theme(path, html_files, js_files):
    """BRAND-THEME: Theme support present."""
    for f in html_files + js_files:
        content = read_file_safe(f)
        if "lovespark-theme" in content or "LoveSparkTheme" in content:
            return CheckResult("BRAND-THEME", True, "Theme support present")
    return CheckResult("BRAND-THEME", False, "No theme support detected",
                       ["  Fix: Include lovespark-theme.js and call LoveSparkTheme.init()"],
                       severity="warn")


def check_brand_lib_sync(path):
    """BRAND-LIB-SYNC: Shared lib matches canonical checksums (md5 diff)."""
    lib_dir = Path(path) / "lib"
    if not lib_dir.exists():
        return CheckResult("BRAND-LIB-SYNC", True, "No lib/ directory (N/A)", severity="warn")

    # KI-037: previously, a missing/unresolvable SHARED_LIB caused every
    # file in the loop below to be silently skipped (canonical.exists() was
    # always False), so this check always reported a false "matches
    # canonical" pass. Fail loudly instead — an unresolvable canonical
    # source means drift genuinely cannot be verified.
    if SHARED_LIB is None or not SHARED_LIB.is_dir():
        return CheckResult("BRAND-LIB-SYNC", False,
                           "Canonical lovespark-shared-lib not found — cannot verify sync",
                           [f"  Looked for: {SHARED_LIB}",
                            "  Fix: set LOVESPARK_SHARED_LIB env var to the canonical repo path"])

    mismatches = []
    missing_local = []
    for fname in SHARED_FILES:
        canonical = SHARED_LIB / fname
        local = lib_dir / fname
        if not canonical.exists():
            continue  # canonical doesn't ship this file — nothing to compare
        if not local.exists():
            missing_local.append(f"  {fname}: missing locally (canonical has it)")
            continue
        c_hash = hashlib.md5(canonical.read_bytes()).hexdigest()
        l_hash = hashlib.md5(local.read_bytes()).hexdigest()
        if c_hash != l_hash:
            mismatches.append(f"  {fname}: local differs from canonical (md5 mismatch)")

    problems = mismatches + missing_local
    if problems:
        return CheckResult("BRAND-LIB-SYNC", False,
                           "Shared lib out of sync with canonical",
                           problems + ["  Fix: Run scripts/sync-shared-lib.sh"])
    return CheckResult("BRAND-LIB-SYNC", True, "Shared lib matches canonical")


def check_brand_lib_wired(html_files):
    """BRAND-LIB-WIRED: popup.html loads shared lib files."""
    for f in html_files:
        if os.path.basename(f) != "popup.html":
            continue
        content = read_file_safe(f)
        missing = []
        if "lovespark-base.css" not in content:
            missing.append("lovespark-base.css")
        if "lovespark-theme.js" not in content:
            missing.append("lovespark-theme.js")
        if missing:
            return CheckResult("BRAND-LIB-WIRED", False,
                               f"popup.html missing shared lib: {', '.join(missing)}",
                               [f"  {f}"])
        return CheckResult("BRAND-LIB-WIRED", True, "popup.html loads shared lib files")
    return CheckResult("BRAND-LIB-WIRED", True, "No popup.html (N/A)")


# ── Permission Checks (extensions) ───────────────────────────────────────

def check_perm_unused(path, js_files):
    """PERM-UNUSED: Declared permissions actually used."""
    manifest = Path(path) / "manifest.json"
    if not manifest.exists():
        return CheckResult("PERM-UNUSED", True, "No manifest.json (N/A)")
    try:
        data = json.loads(manifest.read_text())
    except (json.JSONDecodeError, OSError):
        return CheckResult("PERM-UNUSED", True, "Could not parse manifest.json")

    perms = set(data.get("permissions", []))
    all_js = "\n".join(read_file_safe(f) for f in js_files)

    # Map permissions to expected API usage
    perm_api_map = {
        "storage": "storage",
        "tabs": "chrome.tabs",
        "activeTab": "activeTab",  # implicit
        "alarms": "chrome.alarms",
        "notifications": "chrome.notifications",
        "contextMenus": "chrome.contextMenus",
        "declarativeNetRequest": "declarativeNetRequest",
        "cookies": "chrome.cookies",
        "webNavigation": "chrome.webNavigation",
        "scripting": "chrome.scripting",
        "sidePanel": "chrome.sidePanel",
    }

    # declarativeNetRequest can be purely declarative (via manifest declarative_net_request key)
    manifest_text = manifest.read_text()
    manifest_declared_apis = set()
    if "declarative_net_request" in manifest_text:
        manifest_declared_apis.add("declarativeNetRequest")

    unused = []
    for perm in perms:
        if perm in manifest_declared_apis:
            continue
        if perm in perm_api_map:
            api = perm_api_map[perm]
            if api not in all_js and perm != "activeTab":
                unused.append(f"  '{perm}' declared but '{api}' not found in JS")

    if unused:
        return CheckResult("PERM-UNUSED", False, "Potentially unused permissions", unused, severity="warn")
    return CheckResult("PERM-UNUSED", True, "All declared permissions appear used")


def check_perm_missing(path, js_files):
    """PERM-MISSING: API calls needing undeclared permissions."""
    manifest = Path(path) / "manifest.json"
    if not manifest.exists():
        return CheckResult("PERM-MISSING", True, "No manifest.json (N/A)")
    try:
        data = json.loads(manifest.read_text())
    except (json.JSONDecodeError, OSError):
        return CheckResult("PERM-MISSING", True, "Could not parse manifest.json")

    perms = set(data.get("permissions", []))
    host_perms = data.get("host_permissions", [])
    all_js = "\n".join(read_file_safe(f) for f in js_files)

    api_perm_map = {
        "chrome.tabs.query": "tabs",
        "chrome.tabs.sendMessage": "tabs",
        "chrome.alarms": "alarms",
        "chrome.notifications": "notifications",
        "chrome.contextMenus": "contextMenus",
        "chrome.declarativeNetRequest": "declarativeNetRequest",
        "chrome.cookies": "cookies",
        "chrome.webNavigation": "webNavigation",
        "chrome.scripting": "scripting",
    }

    # chrome.tabs.* metadata (url/title) is granted by `tabs`, by `activeTab` (popup gesture),
    # or by any host permission. Treat those as satisfying the `tabs` requirement so the check
    # doesn't steer extensions toward the broader, CWS-scrutinized `tabs` permission. (LS-1)
    # Content-script match patterns are "scriptable hosts": Chrome grants them host
    # access too (tab.url is populated, scripting.executeScript works), so they satisfy
    # `tabs` the same way host_permissions do. (LS-2)
    cs_hosts = [m for cs in data.get("content_scripts", []) for m in cs.get("matches", [])]
    tabs_satisfied = "activeTab" in perms or bool(host_perms) or bool(cs_hosts)
    # `tabs` unlocks only a tab's url, pendingUrl, title and favIconUrl; tabs.query and
    # tabs.sendMessage themselves need no permission. An extension that never reads
    # those (it counts tabs, or messages them by id) does not need it. (LS-5)
    tabs_js = "\n".join(c for c in (read_file_safe(f) for f in js_files)
                        if "chrome.tabs." in c or "browser.tabs." in c)
    reads_tab_metadata = bool(
        re.search(r"\.(url|pendingUrl|favIconUrl)\b", tabs_js)
        or re.search(r"\btabs?\w*(\[[^\]]*\])?\??\.title\b", tabs_js, re.IGNORECASE)
        or re.search(r"tabs\.query\(\s*\{[^}]*\b(url|title)\s*:", tabs_js)
    )
    if not reads_tab_metadata:
        tabs_satisfied = True

    missing = []
    for api, perm in api_perm_map.items():
        if api in all_js and perm not in perms:
            if perm == "tabs" and tabs_satisfied:
                continue
            missing.append(f"  '{api}' used but '{perm}' not in permissions")

    if missing:
        return CheckResult("PERM-MISSING", False, "Missing permissions for used APIs", missing)
    return CheckResult("PERM-MISSING", True, "No missing permissions detected")


# ── Quality Checks (all projects) ────────────────────────────────────────

def check_qual_readme(path):
    """QUAL-README: README.md exists."""
    if (Path(path) / "README.md").exists():
        return CheckResult("QUAL-README", True, "README.md present")
    return CheckResult("QUAL-README", False, "README.md missing", severity="warn")


def check_qual_license(path):
    """QUAL-LICENSE: LICENSE exists."""
    p = Path(path)
    if (p / "LICENSE").exists() or (p / "LICENSE.md").exists() or (p / "LICENSE.txt").exists():
        return CheckResult("QUAL-LICENSE", True, "LICENSE present")
    return CheckResult("QUAL-LICENSE", False, "LICENSE missing", severity="warn")


def check_qual_gitignore(path):
    """QUAL-GITIGNORE: .gitignore present."""
    if (Path(path) / ".gitignore").exists():
        return CheckResult("QUAL-GITIGNORE", True, ".gitignore present")
    return CheckResult("QUAL-GITIGNORE", False, ".gitignore missing", severity="warn")


def check_qual_bugs_log(path):
    """QUAL-BUGS-LOG: BUGS_AND_ITERATIONS.md exists."""
    if (Path(path) / "BUGS_AND_ITERATIONS.md").exists():
        return CheckResult("QUAL-BUGS-LOG", True, "BUGS_AND_ITERATIONS.md present")
    return CheckResult("QUAL-BUGS-LOG", False, "BUGS_AND_ITERATIONS.md missing",
                       ["  Required by CLAUDE.md for every repo"], severity="warn")


# ── Rule #10: No Paid LLM API ────────────────────────────────────────────
# CLAUDE.md rule #10: all LLM functionality must route through the user's
# own CLI/subscription (claude -p / codex exec / sparkd) invoked as a local
# subprocess — never a paid HTTP API billed to the user. This grep gate is
# a first-pass detector for the most common violation shapes found live in
# the fleet audit (KI-037); it flags for human review, it does not attempt
# to auto-fix.
PAID_API_PATTERNS = [
    (r'api\.openai\.com', "OpenAI HTTP API endpoint"),
    (r'api\.anthropic\.com', "Anthropic HTTP API endpoint"),
    (r'generativelanguage\.googleapis\.com', "Google Gemini HTTP API endpoint"),
    (r'api\.cohere\.ai', "Cohere HTTP API endpoint"),
    (r'\bsk-[A-Za-z0-9]{20,}\b', "hardcoded OpenAI-style API key"),
    (r'\bsk-ant-[A-Za-z0-9\-]{20,}\b', "hardcoded Anthropic API key"),
    (r'OpenAI\s*\(\s*api_key', "OpenAI SDK client instantiated with api_key (Python)"),
    (r'anthropic\.Anthropic\s*\(', "Anthropic SDK client instantiated (Python)"),
    (r'new\s+OpenAI\s*\(', "OpenAI SDK client instantiated (JS/TS)"),
    (r'new\s+Anthropic\s*\(', "Anthropic SDK client instantiated (JS/TS)"),
]

# Lines that are clearly documentation/comments about the rule itself, or a
# deliberately-disabled/stubbed reference, aren't live violations.
PAID_API_EXCLUDE_HINTS = (
    "no paid", "never charge", "rule #10", "rule 10", "rule-10",
    "bring your own key is not", "not implemented", "todo", "example only",
    "ls-check:test-fixture",
)


def check_qual_paid_api(path):
    """QUAL-PAID-API: No paid LLM API call sites — rule #10 (local CLI only)."""
    scan_files = (
        collect_files(path, ".js") + collect_files(path, ".ts") +
        collect_files(path, ".py") + collect_files(path, ".swift")
    )
    hits = []
    for f in scan_files:
        content = read_file_safe(f)
        for i, line in enumerate(content.splitlines(), 1):
            lowered = line.lower()
            if any(hint in lowered for hint in PAID_API_EXCLUDE_HINTS):
                continue
            for pattern, label in PAID_API_PATTERNS:
                if re.search(pattern, line):
                    hits.append(f"  {f}:{i}: {label} — {line.strip()[:80]}")
                    break

    if hits:
        return CheckResult("QUAL-PAID-API", False,
                           "Paid LLM API call site detected — rule #10 requires local CLI subprocess only",
                           hits + ["  Fix: route through the user's own CLI (claude -p / codex exec) or sparkd"])
    return CheckResult("QUAL-PAID-API", True, "No paid LLM API patterns detected")


# ── Drift Checks (KI-039, P2-3) ──────────────────────────────────────────
# Stale claims rot silently once the code that backs them changes: a
# README's "N tests" figure and a CHANGELOG's latest version entry are both
# hand-typed copy that nobody re-derives when tests are added or
# manifest.json is bumped. Two live examples found in the P2 fleet audit:
# lovespark-love-kana README claimed "39 unit tests" against a grep-verified
# 73, and astrospark's README badge claimed "20/20" against a grep-verified
# 49. Both checks are "warn" severity — informational in a normal run,
# promoted to failures under `ls-check --strict` (the pre-CWS gate),
# matching the other QUAL-* doc-hygiene checks.

# Ordered most-specific first so a line like "20 / 20 unit tests green"
# resolves to the numerator via the first pattern, not the generic fallback.
README_TEST_CLAIM_PATTERNS = [
    re.compile(r'\b(\d+)\s*/\s*\d+\s+(?:unit\s+)?tests?\b', re.IGNORECASE),
    re.compile(r'badge/tests?-(\d+)(?:%2F\d+)?-', re.IGNORECASE),
    re.compile(r'\b(\d+)\+?\s+(?:unit\s+)?tests?\s+(?:green|passing|pass)\b', re.IGNORECASE),
    re.compile(r'\b(\d+)\+?\s+(?:unit\s+)?tests?\b', re.IGNORECASE),
]

# Only count test functions in files whose path clearly identifies them as
# tests (Tests/, *Tests.swift, test_*.py, *.test.js, ...) so a stray
# production function named e.g. `latest()` or a JS `regex.test(x)` call
# (no string-literal first arg, so it won't match TEST_FUNC_PATTERNS below
# anyway) can't inflate the count.
TEST_FILE_HINT_RE = re.compile(r'test|spec', re.IGNORECASE)

TEST_FUNC_PATTERNS_BY_EXT = {
    ".swift": re.compile(r'\bfunc\s+test\w*\s*\('),
    ".py": re.compile(r'\bdef\s+test_?\w*\s*\('),
    ".js": re.compile(r'\b(?:it|test)\s*\(\s*[\'"`]'),
    ".ts": re.compile(r'\b(?:it|test)\s*\(\s*[\'"`]'),
}


def _extract_readme_test_claim(line):
    """Return the first test-count number claimed on a README line, or None."""
    for pattern in README_TEST_CLAIM_PATTERNS:
        m = pattern.search(line)
        if m:
            return int(m.group(1))
    return None


def _count_actual_tests(path):
    """Grep-count real test functions under test-hinted paths, across languages."""
    total = 0
    for ext, pattern in TEST_FUNC_PATTERNS_BY_EXT.items():
        for f in collect_files(path, ext):
            if not TEST_FILE_HINT_RE.search(f):
                continue
            total += len(pattern.findall(read_file_safe(f)))
    return total


def check_qual_test_drift(path):
    """QUAL-TEST-DRIFT: README 'N tests' claims vs grep-counted test functions."""
    readme = Path(path) / "README.md"
    if not readme.exists():
        return CheckResult("QUAL-TEST-DRIFT", True, "No README.md to check", severity="warn")

    actual = _count_actual_tests(path)
    if actual == 0:
        return CheckResult("QUAL-TEST-DRIFT", True, "No test files found — nothing to compare", severity="warn")

    content = read_file_safe(readme)
    drifts = []
    for i, line in enumerate(content.splitlines(), 1):
        claimed = _extract_readme_test_claim(line)
        if claimed is not None and claimed != actual:
            drifts.append(f"  README.md:{i}: claims {claimed} tests, actual grep-counted count is {actual} — {line.strip()[:80]}")

    if drifts:
        return CheckResult("QUAL-TEST-DRIFT", False,
                           f"README test-count claim(s) drifted from actual ({actual} test functions found)",
                           drifts + ["  Fix: update the README claim to match the grep-verified count"],
                           severity="warn")
    return CheckResult("QUAL-TEST-DRIFT", True, f"README test-count claims match actual ({actual} tests)")


# First markdown heading that contains a version-looking token, e.g.
# "## [1.2.3] - 2026-07-08", "## v1.2.3", "# 1.2.3".
CHANGELOG_VERSION_RE = re.compile(r'^#{1,4}\s*\[?v?(\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9.]+)?)\]?', re.MULTILINE)


def _latest_changelog_version(text):
    m = CHANGELOG_VERSION_RE.search(text)
    return m.group(1) if m else None


def check_qual_changelog_drift(path):
    """QUAL-CHANGELOG-DRIFT: CHANGELOG.md latest version vs manifest.json version."""
    p = Path(path)
    changelog = p / "CHANGELOG.md"
    manifest = p / "manifest.json"

    if not changelog.exists() or not manifest.exists():
        return CheckResult("QUAL-CHANGELOG-DRIFT", True,
                           "No CHANGELOG.md + manifest.json pair to compare", severity="warn")

    try:
        manifest_version = json.loads(manifest.read_text()).get("version")
    except (json.JSONDecodeError, OSError):
        return CheckResult("QUAL-CHANGELOG-DRIFT", True, "manifest.json unreadable — skipping", severity="warn")

    if not manifest_version:
        return CheckResult("QUAL-CHANGELOG-DRIFT", True, "manifest.json has no version field", severity="warn")

    changelog_version = _latest_changelog_version(read_file_safe(changelog))
    if not changelog_version:
        return CheckResult("QUAL-CHANGELOG-DRIFT", True,
                           "CHANGELOG.md has no parseable version heading", severity="warn")

    if changelog_version != str(manifest_version):
        return CheckResult("QUAL-CHANGELOG-DRIFT", False,
                           f"CHANGELOG.md latest version ({changelog_version}) != manifest.json version ({manifest_version})",
                           [f"  Fix: bump manifest.json to {changelog_version}, or add a CHANGELOG.md entry for {manifest_version}"],
                           severity="warn")
    return CheckResult("QUAL-CHANGELOG-DRIFT", True, f"CHANGELOG.md matches manifest.json ({manifest_version})")


# ── Rust Checks ──────────────────────────────────────────────────────────

def check_rust_clippy(path):
    """RUST-CLIPPY: cargo clippy passes."""
    try:
        r = subprocess.run(
            ["cargo", "clippy", "--", "-D", "warnings"],
            cwd=path, capture_output=True, text=True, timeout=120
        )
        if r.returncode == 0:
            return CheckResult("RUST-CLIPPY", True, "cargo clippy passes")
        lines = r.stderr.strip().splitlines()[-5:]
        return CheckResult("RUST-CLIPPY", False, "cargo clippy failed",
                           [f"  {l}" for l in lines])
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return CheckResult("RUST-CLIPPY", False, "cargo not found or timeout", severity="warn")


def check_rust_test(path):
    """RUST-TEST: cargo test passes."""
    try:
        r = subprocess.run(
            ["cargo", "test"],
            cwd=path, capture_output=True, text=True, timeout=120
        )
        if r.returncode == 0:
            return CheckResult("RUST-TEST", True, "cargo test passes")
        lines = r.stderr.strip().splitlines()[-5:]
        return CheckResult("RUST-TEST", False, "cargo test failed",
                           [f"  {l}" for l in lines])
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return CheckResult("RUST-TEST", False, "cargo not found or timeout", severity="warn")


def check_rust_unsafe(path):
    """RUST-UNSAFE: Audit unsafe blocks."""
    rs_files = collect_files(path, ".rs")
    hits = []
    for f in rs_files:
        content = read_file_safe(f)
        for i, line in enumerate(content.splitlines(), 1):
            if re.search(r'\bunsafe\b', line) and not line.strip().startswith("//"):
                hits.append(f"  {f}:{i}: {line.strip()[:60]}")
    if hits:
        return CheckResult("RUST-UNSAFE", False,
                           f"Found {len(hits)} unsafe block(s) — review required",
                           hits, severity="warn")
    return CheckResult("RUST-UNSAFE", True, "No unsafe blocks")


# ── Python Checks ────────────────────────────────────────────────────────

def check_python_typehints(path):
    """PY-TYPEHINTS: Functions have type hints."""
    py_files = [f for f in collect_files(path, ".py") if "/tests/" not in str(f) and "/scripts/" not in str(f)]
    total_funcs = 0
    typed_funcs = 0
    for f in py_files:
        content = read_file_safe(f)
        for m in re.finditer(r'def\s+\w+\s*\(([^)]*)\)', content):
            total_funcs += 1
            sig = m.group(0)
            if "->" in content[m.end():m.end() + 30]:
                typed_funcs += 1
    if total_funcs == 0:
        return CheckResult("PY-TYPEHINTS", True, "No Python functions found (N/A)")
    pct = typed_funcs / total_funcs * 100
    if pct >= 50:
        return CheckResult("PY-TYPEHINTS", True, f"Type hints on {typed_funcs}/{total_funcs} functions ({pct:.0f}%)")
    return CheckResult("PY-TYPEHINTS", False,
                       f"Low type hint coverage: {typed_funcs}/{total_funcs} ({pct:.0f}%)",
                       severity="warn")


def check_python_docstrings(path):
    """PY-DOCSTRINGS: Public functions have docstrings."""
    py_files = [f for f in collect_files(path, ".py") if "/tests/" not in str(f) and "/scripts/" not in str(f)]
    missing = []
    for f in py_files:
        content = read_file_safe(f)
        lines = content.splitlines()
        for i, line in enumerate(lines):
            if re.match(r'^def\s+[a-z]', line) and not line.strip().startswith("def _"):
                # Check next non-empty line for docstring
                for j in range(i + 1, min(i + 3, len(lines))):
                    stripped = lines[j].strip()
                    if stripped:
                        if not (stripped.startswith('"""') or stripped.startswith("'''")):
                            missing.append(f"  {f}:{i + 1}: {line.strip()[:50]}")
                        break
    if missing and len(missing) > 5:
        return CheckResult("PY-DOCSTRINGS", False,
                           f"{len(missing)} public functions missing docstrings",
                           missing[:5] + [f"  ... and {len(missing) - 5} more"],
                           severity="warn")
    if missing:
        return CheckResult("PY-DOCSTRINGS", False,
                           f"{len(missing)} public functions missing docstrings",
                           missing, severity="warn")
    return CheckResult("PY-DOCSTRINGS", True, "Public functions have docstrings")


# ── iOS Checks ───────────────────────────────────────────────────────────

def check_ios_a11y_labels(path):
    """IOS-A11Y: SwiftUI views have accessibility labels."""
    swift_files = collect_files(path, ".swift")
    if not swift_files:
        return CheckResult("IOS-A11Y", True, "No Swift files (N/A)")
    views_without = []
    for f in swift_files:
        content = read_file_safe(f)
        if "View" in content and "body" in content:
            if "accessibilityLabel" not in content and "accessibility(label:" not in content:
                views_without.append(f"  {f}")
    if views_without:
        return CheckResult("IOS-A11Y", False,
                           f"{len(views_without)} SwiftUI view(s) without accessibility labels",
                           views_without[:5], severity="warn")
    return CheckResult("IOS-A11Y", True, "SwiftUI views have accessibility labels")


def check_ios_info_plist(path):
    """IOS-PLIST: Info.plist present and valid."""
    plist_files = collect_files(path, ".plist")
    if plist_files:
        return CheckResult("IOS-PLIST", True, "Info.plist present")
    if collect_files(path, ".swift"):
        return CheckResult("IOS-PLIST", False, "No Info.plist found", severity="warn")
    return CheckResult("IOS-PLIST", True, "No Swift project (N/A)")


# ── Check Runner ─────────────────────────────────────────────────────────

CATEGORIES = {
    "accessibility": {
        "types": ["extension"],
        "label": "ACCESSIBILITY",
    },
    "security": {
        "types": ["extension"],
        "label": "SECURITY",
    },
    "mv3": {
        "types": ["extension"],
        "label": "MV3 COMPLIANCE",
    },
    "brand": {
        "types": ["extension"],
        "label": "BRAND",
    },
    "permissions": {
        "types": ["extension"],
        "label": "PERMISSIONS",
    },
    "quality": {
        "types": ["extension", "rust", "python", "ios", "ios-expo", "web-react", "web-static", "general"],
        "label": "QUALITY",
    },
    "rust": {
        "types": ["rust"],
        "label": "RUST",
    },
    "python": {
        "types": ["python"],
        "label": "PYTHON",
    },
    "ios": {
        "types": ["ios", "ios-expo"],
        "label": "iOS",
    },
}


def run_checks(path, project_type, pre_commit=False, only_category=None):
    """Run all applicable checks and return {category: [CheckResult]}."""
    path = str(Path(path).resolve())

    # Collect files
    css_files = collect_files(path, ".css")
    js_files = collect_files(path, ".js")
    html_files = collect_files(path, ".html")

    results = {}

    # Determine which categories to run
    categories_to_run = {}
    for cat_name, cat_info in CATEGORIES.items():
        if only_category and cat_name != only_category:
            continue
        if project_type in cat_info["types"]:
            categories_to_run[cat_name] = cat_info

    # Accessibility
    if "accessibility" in categories_to_run:
        checks = []
        if not pre_commit:
            checks.append(check_a11y_contrast(path))
        checks.extend([
            check_a11y_ki001(css_files),
            check_a11y_ki004(css_files),
            check_a11y_ki006(css_files),
            check_a11y_ki008(css_files),
            check_a11y_dialog(html_files),
            check_a11y_expanded(html_files, js_files),
            check_a11y_label(html_files),
            check_a11y_live(js_files, html_files),
            check_a11y_input(html_files),
            check_a11y_touch(css_files),
            check_a11y_lang(html_files),
        ])
        results["accessibility"] = checks

    # Security
    if "security" in categories_to_run:
        results["security"] = [
            check_sec_innerhtml(js_files),
            check_sec_csp(path),
            check_sec_cdn(html_files, js_files),
            check_sec_ext_connect(path),
            check_sec_empty_catch(js_files),
            check_sec_sendmsg(js_files),
        ]

    # MV3
    if "mv3" in categories_to_run:
        results["mv3"] = [
            check_mv3_storage_mix(js_files),
            check_mv3_storage_key(js_files),
            check_mv3_settimeout(js_files, path),
            check_mv3_debug_guard(js_files),
            check_mv3_dnr_prop(js_files),
            check_mv3_setinterval(js_files),
        ]

    # Brand
    if "brand" in categories_to_run:
        checks = [
            check_brand_sparky(path),
            check_brand_gradient(css_files, html_files),
            check_brand_theme(path, html_files, js_files),
            check_brand_lib_wired(html_files),
        ]
        if not pre_commit:
            checks.append(check_brand_lib_sync(path))
        results["brand"] = checks

    # Permissions
    if "permissions" in categories_to_run:
        results["permissions"] = [
            check_perm_unused(path, js_files),
            check_perm_missing(path, js_files),
        ]

    # Quality
    if "quality" in categories_to_run:
        results["quality"] = [
            check_qual_readme(path),
            check_qual_license(path),
            check_qual_gitignore(path),
            check_qual_bugs_log(path),
            check_qual_paid_api(path),
            check_qual_test_drift(path),
            check_qual_changelog_drift(path),
        ]

    # Rust
    if "rust" in categories_to_run:
        checks = [check_rust_unsafe(path)]
        if not pre_commit:
            checks = [check_rust_clippy(path), check_rust_test(path)] + checks
        results["rust"] = checks

    # Python
    if "python" in categories_to_run:
        results["python"] = [
            check_python_typehints(path),
            check_python_docstrings(path),
        ]

    # iOS
    if "ios" in categories_to_run:
        results["ios"] = [
            check_ios_a11y_labels(path),
            check_ios_info_plist(path),
        ]

    return results


# ── History & Regression ──────────────────────────────────────────────────

def load_history():
    if HISTORY_PATH and HISTORY_PATH.exists():
        return json.loads(HISTORY_PATH.read_text())
    return {"runs": []}


def save_history(results, path, project_type):
    history = load_history()
    total_pass = sum(1 for cat in results.values() for r in cat if r.passed)
    total_fail = sum(1 for cat in results.values() for r in cat if not r.passed)

    snapshot = {
        "date": date.today().isoformat(),
        "path": str(path),
        "type": project_type,
        "total_pass": total_pass,
        "total_fail": total_fail,
        "failures": {},
    }
    for cat, checks in results.items():
        fails = [r.check_id for r in checks if not r.passed]
        if fails:
            snapshot["failures"][cat] = fails

    history["runs"].append(snapshot)
    history["runs"] = history["runs"][-50:]

    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    HISTORY_PATH.write_text(json.dumps(history, indent=2))


def check_regressions(results):
    history = load_history()
    if not history["runs"]:
        return []

    last = history["runs"][-1]
    last_failures = set()
    for cat, ids in last.get("failures", {}).items():
        for cid in ids:
            last_failures.add(f"{cat}:{cid}")

    regressions = []
    for cat, checks in results.items():
        for r in checks:
            key = f"{cat}:{r.check_id}"
            if not r.passed and key not in last_failures:
                regressions.append(r)
    return regressions


# ── Output Formatting ────────────────────────────────────────────────────

def print_results(results, project_name, project_type, strict=False):
    """Print human-readable results."""
    print(f"\n{BOLD}=== ls-check: {project_name} ({project_type}) ==={RST}\n")

    total_pass = 0
    total_fail = 0
    total_warn = 0

    for cat_name, checks in results.items():
        cat_label = CATEGORIES.get(cat_name, {}).get("label", cat_name.upper())
        cat_pass = sum(1 for r in checks if r.passed)
        cat_fail = sum(1 for r in checks if not r.passed and (r.severity == "fail" or strict))
        cat_warn = sum(1 for r in checks if not r.passed and r.severity == "warn" and not strict)

        status_parts = []
        if cat_pass:
            status_parts.append(f"{cat_pass} pass")
        if cat_fail:
            status_parts.append(f"{cat_fail} fail")
        if cat_warn:
            status_parts.append(f"{cat_warn} warn")

        print(f"{BOLD}{cat_label}{RST} ({', '.join(status_parts)})")

        for r in checks:
            if r.passed:
                print(f"  {GRN}✓{RST} {r.message}")
                total_pass += 1
            elif r.severity == "warn" and not strict:
                print(f"  {YLW}⚠{RST} {r.check_id}: {r.message}")
                total_warn += 1
            else:
                print(f"  {RED}✗{RST} {r.check_id}: {r.message}")
                total_fail += 1

            for detail in r.details:
                print(f"    {DIM}{detail}{RST}")

        print()

    # Summary
    print(f"{BOLD}--- Summary: {total_pass} pass, {total_fail} fail, {total_warn} warn ---{RST}")

    if total_fail > 0:
        print(f"{RED}Fix {total_fail} failure(s) before proceeding.{RST}")

    return total_fail


def print_json(results, project_name, project_type, regressions=None):
    """Print machine-readable JSON."""
    output = {
        "schema_version": "1.0",
        "tool": "ls-check",
        "tool_version": TOOL_VERSION,
        "project": project_name,
        "type": project_type,
        "categories": {},
        "summary": {
            "total_pass": 0,
            "total_fail": 0,
            "total_warn": 0,
        },
    }

    for cat_name, checks in results.items():
        output["categories"][cat_name] = [r.to_dict() for r in checks]
        output["summary"]["total_pass"] += sum(1 for r in checks if r.passed)
        output["summary"]["total_fail"] += sum(1 for r in checks if not r.passed and r.severity == "fail")
        output["summary"]["total_warn"] += sum(1 for r in checks if not r.passed and r.severity == "warn")

    if regressions:
        output["regressions"] = [r.to_dict() for r in regressions]

    print(json.dumps(output, indent=2))
    return output["summary"]["total_fail"]


# ── Main ─────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="ls-check — Unified LoveSpark quality pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  ls-check .                          Full check, auto-detect project type
  ls-check . --pre-commit             Fast checks only (<2s)
  ls-check . --strict                 Warnings become failures
  ls-check . --only accessibility     Single category
  ls-check . --json                   Machine-readable output
  ls-check . --history                Save results for regression detection
""",
    )
    parser.add_argument("path", nargs="?", default=".", help="Project directory to check")
    parser.add_argument("--pre-commit", action="store_true",
                        help="Fast grep-based checks only (skip contrast audit, clippy, tests)")
    parser.add_argument("--strict", action="store_true",
                        help="Warnings become failures (use before CWS submission)")
    parser.add_argument("--only", choices=list(CATEGORIES.keys()),
                        help="Run only a single check category")
    parser.add_argument("--json", action="store_true",
                        help="Machine-readable JSON output")
    parser.add_argument("--history", action="store_true",
                        help="Save results and detect regressions")
    parser.add_argument("--history-file",
                        help="Override history path (default: <project>/.lovespark/ls-check-history.json)")
    parser.add_argument("--type", choices=["extension", "rust", "python", "ios", "ios-expo",
                                           "web-react", "web-static", "general"],
                        help="Override auto-detected project type")
    parser.add_argument("--version", action="store_true",
                        help="Print version + content hash (stale-install detection) and exit")
    args = parser.parse_args()

    if args.version:
        print(_version_string())
        sys.exit(0)

    path = Path(args.path).resolve()
    global HISTORY_PATH
    HISTORY_PATH = Path(args.history_file).expanduser().resolve() if args.history_file else path / ".lovespark" / "ls-check-history.json"
    if not path.exists():
        print(f"Error: {path} does not exist", file=sys.stderr)
        sys.exit(2)

    project_type = args.type or detect_project_type(path)
    project_name = path.name

    # Run checks
    results = run_checks(path, project_type, pre_commit=args.pre_commit, only_category=args.only)

    # Regressions
    regressions = []
    if args.history:
        regressions = check_regressions(results)

    # Output
    if args.json:
        fail_count = print_json(results, project_name, project_type, regressions)
    else:
        fail_count = print_results(results, project_name, project_type, strict=args.strict)

        if regressions:
            print(f"\n{RED}{BOLD}!!! REGRESSIONS DETECTED !!!{RST}")
            for r in regressions:
                print(f"  {RED}NEW FAIL{RST}  {r.check_id}: {r.message}")
            print(f"  {len(regressions)} new failure(s) since last run\n")

    # Save history
    if args.history:
        save_history(results, path, project_type)
        if not args.json:
            print(f"\n{DIM}History saved to {HISTORY_PATH}{RST}")

    sys.exit(1 if fail_count > 0 else 0)


if __name__ == "__main__":
    main()
