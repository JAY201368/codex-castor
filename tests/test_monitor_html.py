"""Dependency-free document and v2 monitor contract checks."""

from html.parser import HTMLParser
from pathlib import Path
import re
import shutil
import subprocess
import unittest

MONITOR = Path(__file__).resolve().parents[1] / "mcp" / "monitor.html"


class MonitorDocument(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.doctype = ""
        self.tags = []
        self.scripts = []
        self.in_script = False
        self.feed(text)
        self.close()

    def handle_decl(self, declaration):
        self.doctype = declaration.lower()

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag == "script":
            self.in_script = True
            self.scripts.append("")

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.scripts[-1] += data


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.html = MONITOR.read_text(encoding="utf-8")
        self.document = MonitorDocument(self.html)

    def test_html5_document_has_no_external_dependencies(self):
        self.assertEqual(self.document.doctype, "doctype html")
        self.assertLess(MONITOR.stat().st_size, 10 * 1024 * 1024)
        tags = [tag for tag, _ in self.document.tags]
        for tag in ("html", "head", "title", "style", "body", "main", "script"):
            self.assertEqual(tags.count(tag), 1, tag)
        for tag, attrs in self.document.tags:
            self.assertNotIn(tag, ("base", "link", "iframe", "source"))
            self.assertFalse({"src", "srcset"} & attrs.keys())
            self.assertFalse(any(key.startswith("on") for key in attrs))
        self.assertIsNone(re.search(r"https?://|@import\b|\burl\s*\(", self.html, re.IGNORECASE))

    def test_mcp_bridge_methods_and_listener_order(self):
        script, = self.document.scripts
        for token in ("ui/initialize", "ui/notifications/initialized", "2026-01-26",
                      "ui/notifications/tool-result", "ui/notifications/host-context-changed",
                      "ui/notifications/tool-input", "ping", "tools/call", "codex_monitor", "codex_cancel",
                      "structuredContent", "availableDisplayModes", "postMessage"):
            with self.subTest(token=token):
                self.assertIn(token, script)
        self.assertLess(script.index('window.addEventListener("message"'), script.index('method: "ui/initialize"'))

    @unittest.skipUnless(shutil.which("node"), "Node is optional")
    def test_script_syntax(self):
        script, = self.document.scripts
        subprocess.run(["node", "--check"], input=script, encoding="utf-8", capture_output=True, check=True)

    def test_theme_and_goal_hierarchy(self):
        for name in ("show-goals", "show-analytics", "all", "active", "needs-review", "unrated",
                     "excluded", "archived", "quota-chip", "live-section", "project-section", "detail-layer", "sub-layer"):
            self.assertIn(f'id="{name}"', self.html)
        for token in ('--color-background-primary', '--fb-bg', 'data-theme="dark"', 'class="mark"',
                      'var(--dots)', 'backdrop-filter: blur', 'compositionstart', 'compositionend',
                      'captureDisclosures', 'preventScroll', 'detailState.roundId', 'expandedProjects'):
            self.assertIn(token, self.html)
        self.assertIn("excluded-card", self.html)
        self.assertNotIn("select", [tag for tag, _ in self.document.tags])

    def test_round_contract_and_no_legacy_surface(self):
        script, = self.document.scripts
        for token in ("feedbackVerdicts", "user_first_prompt", "star-filled", "verdict",
                      "data.tasks", "task_id", "task_detail", "telemetry.jsonl", "★", "☆"):
            self.assertNotIn(token, script)
        self.assertNotRegex(script, r"""\.rating\b|["']rating["']|\brating\s*:""")
        for token in ('data?.schema_version !== 2', "data.goals", "data.selected_goal", "data.goal_detail",
                      'call("codex_monitor", args)', 'goal_id: selected', 'include_detail: true',
                      'stream_scope: streamScope()', 'call("codex_feedback", args)',
                      'goal_id: goal.goal_id, batch_excluded: !goal.all_excluded', 'round_id: round.round_id',
                      'quality: change', 'fit: change', 'args.fail_cause', 'excluded: !round.excluded',
                      'note: input.value', 'call("codex_cancel", {round_id, exec_generation})',
                      'const {round_id, exec_generation} = goal.active_round'):
            self.assertIn(token, script)
        footer = script.split("function archiveButton", 1)[1].split("function groupTitle", 1)[0]
        for forbidden in ("axisGroup(", "head_deliverable", "effective_model", "noteEditor(", "batch_excluded"):
            self.assertNotIn(forbidden, footer)
        self.assertIn("event.stopPropagation()", footer)
        self.assertIn("expected_round_id: goal.latest_round.round_id", footer)
        self.assertIn("if (!goal.alive) footer.append(archiveButton(goal, true))", footer)

    def test_goal_and_execution_cards_frame_the_round_picker(self):
        script, = self.document.scripts
        overview = script[script.index("function goalOverview("):script.index("function sessionId(")]
        execution = script[script.index("function roundPanel("):script.index("function metricGrid(")]
        for card, title in ((overview, "Goal details, usage and exclusions"),
                            (execution, "Execution details and routing")):
            self.assertIn(title, card)
            self.assertIn("panel(", card)
            self.assertNotIn("inspector(", card)
            self.assertNotIn('node("details"', card)
        self.assertIn('historyButton("goal"', overview)
        self.assertIn("batchExclusion(goal)", overview)
        sections = re.findall(r'detailSection\("([^"]+)"', script[script.index("function renderDetail("):])
        self.assertLess(sections.index("overview"), sections.index("rounds"))
        self.assertLess(sections.index("rounds"), sections.index("execution"))

    def test_conditional_details_and_analytics(self):
        for token in ('historyButton("session"', 'switchView("detail", item.goal_id, {roundId: item.round_id',
                      "Session round ", "Goal round ", "session_reset",
                      "Disagreement: You vs Gemini", "assessment_history", "quality_rework_count",
                      "baseline_model", "by_bucket_route", "observations", "if (observations.length)",
                      "Judged / All", "Quality metrics omit open and abandoned goals.", "r.lesson",
                      "clean_first_pass_rate", "quality_rework_rate", "overkill_rate", "total_tokens_known",
                      "median_goal_tokens", "median_goal_duration_seconds", "/castor.db"):
            self.assertIn(token, self.html)
        for token in ("policy_follow_rate", "calibration_signals", "overkill_downshift", "capability_shortfall_hint",
                      "evalRoundId", "appendRoundTabs", '"Full session"', '"This goal"'):
            self.assertNotIn(token, self.html)

    def test_excluded_filter_and_shared_session_badge(self):
        filters = self.html.split('id="filters"', 1)[1].split("</div>", 1)[0]
        self.assertIn('<button type="button" id="excluded" aria-pressed="false">Excluded</button>', filters)
        self.assertIn('<button type="button" id="archived" aria-pressed="false">Archived</button>', filters)
        self.assertIn("new Set(goal.shared_session_goals.map(p => p.stream_key))", self.html)
        self.assertNotIn('"Warm"', self.html)
        self.assertIn('filter === "excluded" ? "No excluded goals."', self.html)

    @unittest.skipUnless(shutil.which("node"), "Node is optional")
    def test_review_and_audit_labels(self):
        script, = self.document.scripts
        labels = script[script.index("const pretty ="):script.index("function matches(")]
        cap = script[script.index("const cap ="):].splitlines()[0]
        time = script[script.index("function localTime("):script.index("function readableDuration(")]
        formatters = script[script.index("const reviewActions ="):script.index("function auditHistory(")]
        probe = """
const assert = require("node:assert/strict");
const recorded_at = "2026-12-14T20:45:31Z";
const review = {actor: "orchestrator", axis: "orchestrator_review", revision: 1,
  action: "accept_final", verification_result: "verified_pass"};
const audit = (event, expected) =>
  assert.equal(formatAuditEvent({...event, recorded_at}), expected + " · " + localTime(recorded_at));
audit(review, "Gemini accepted final delivery (verified pass)");
audit({...review, revision: 2, action: "reject", verification_result: "verified_fail",
  severity: "major", root_cause: "model_capability"},
  "Gemini updated review: rejected delivery (verification failed; major, model capability)");
audit({...review, action: "accept_phase", verification_result: "review_only",
  minor_fix_applied: true, minor_fix_summary: "Fixed the heading", severity: "minor", root_cause: "spec_gap"},
  "Gemini accepted phase (review only; minor fix: Fixed the heading; minor, spec gap)");
audit({...review, minor_fix_applied: true}, "Gemini accepted final delivery (verified pass; minor fix applied)");
audit({...review, action: "block", verification_result: "not_run", root_cause: "env_or_permission"},
  "Gemini marked blocked (not run; environment or permission)");
audit({...review, action: "reject", verification_result: "verified_fail", lesson: "Test offline retries."},
  "Gemini rejected delivery (verification failed) · Lesson — Test offline retries.");
audit({axis: "goal_stop", stop_reason: "Scope changed"}, "Gemini stopped goal (abandoned): Scope changed");
audit({axis: "goal_stop", stop_kind: "failed", stop_reason: "Checks failed"}, "Gemini stopped goal (failed): Checks failed");
for (const [fields, expected] of [
  [{axis: "human_quality", quality: "pass"}, "You marked quality as Pass"],
  [{axis: "human_quality", quality: "fail", fail_cause: "spec"}, "You marked quality as Fail (cause: Spec)"],
  [{axis: "human_quality", quality: "clear"}, "You cleared quality rating"],
  [{axis: "human_fit", fit: "underpowered"}, "You rated tier fit as Underpowered"],
  [{axis: "human_fit", fit: "right_sized"}, "You rated tier fit as Right-sized"],
  [{axis: "human_fit", fit: "overkill"}, "You rated tier fit as Overkill"],
  [{axis: "human_fit", fit: "clear"}, "You cleared tier fit rating"],
  [{axis: "human_exclude", excluded: true}, "You excluded this round from stats and examples"],
  [{axis: "human_exclude", excluded: false}, "You included this round in stats and examples"],
  [{axis: "human_note", note: ""}, "You cleared the note"],
  [{axis: "human_note", note: "First"}, 'You added a note: "First"'],
  [{axis: "human_note", revision: 2, note: "Edited"}, 'You updated a note: "Edited"'],
  [{axis: "future_axis", selection_origin: "auto_override"},
    "You recorded future axis (Selection origin: Auto override)"]
]) audit({actor: "human", revision: 1, ...fields}, expected);
assert.deepEqual(formatReview(review), ["Accepted final · Verified pass", "Minor fix: None"]);
assert.deepEqual(formatReview({action: "accept_phase", verification_result: "review_only", minor_fix_applied: true}),
  ["Accepted phase · Review only", "Minor fix: Applied"]);
assert.deepEqual(formatReview({action: "reject", verification_result: "verified_fail", root_cause: "scope_too_large",
  severity: "major"}), ["Rejected · Verification failed", "Minor fix: None · Root cause: Scope too large · Severity: Major"]);
assert.deepEqual(formatReview({action: "block", verification_result: "not_run", minor_fix_applied: true,
  minor_fix_summary: "Fixed the heading"}), ["Blocked · Not run", "Minor fix: Fixed the heading"]);
assert.deepEqual(["analysis_review", "test_chore", "standard", "visual_ui", "repo_bucket", "overkill_downshift",
  "user_specified", "workspace_write", "pending_review", "new_goal", "not_applicable"].map(enumLabel),
  ["Analysis & review", "Test & chore", "Standard", "Visual UI", "Repo bucket", "Overkill downshift",
   "User specified", "Workspace write", "Pending review", "New goal", "Not applicable"]);
assert.equal(fitLabel("unknown"), "Unrated");
"""
        subprocess.run(["node"], input=cap + "\n" + labels + time + formatters + probe,
                       encoding="utf-8", check=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node is optional")
    def test_goal_archive_and_detail_exclusion_confirmation(self):
        script, = self.document.scripts
        self.assertIn("""overview.querySelector('[data-focus="exclude"]').update()""", script)
        self.assertIn(".cancel.confirm, .exclude.confirm", self.html)
        functions = "".join(script[script.index(start):script.index(end)] for start, end in [
            ("const goalFilters =", "let filter ="),
            ("const CONFIRM_TIMEOUT_MS =", "let cancelling ="),
            ("const sameRound =", "const statusKey ="),
            ("function setSnapshot(", "function schedule("),
            ("function monitorRequest(", "async function refresh("),
            ("function switchView(", "function cancelButton("),
            ("function isConfirming(", "function saveFeedback("),
            ("function batchExclusion(", "function pill("),
            ("for (const name of goalFilters) byId(name).addEventListener", 'detailLayer.addEventListener("click"'),
        ])
        probe = """
const assert = require("node:assert/strict");
let view = "goals", selected = "", subView = "", filter = "all", generation = 0;
let goals, detail, missingSelected, detailState, filterCounts, analytics, quota, telemetryDir, receivedResult;
let activeButton, currentTimeout;
const elements = new Map(), events = {}, saved = [], settingsLayer = {hidden: true};
const detailLayer = {}, subLayer = {}, detailView = {replaceChildren() {}}, sectionKeys = new Map();
const feedbackMessages = new Map(), window = {scrollY: 0};
const document = {addEventListener(type, listener) { events[type] = listener; }};
const live = goal => goal.alive;
const refresh = () => {};
function node(tag, cls, textContent) {
  const classes = new Set((cls || "").split(" "));
  return {cls, textContent, dataset: {}, children: [], attrs: {},
    append(...children) { this.children.push(...children); },
    focus() { document.activeElement = this; },
    addEventListener(type, listener) { this[type] = listener; },
    setAttribute(name, value) { this.attrs[name] = value; },
    removeAttribute(name) { delete this.attrs[name]; },
    replaceChildren() {},
    classList: {contains: key => classes.has(key),
      toggle(key, enabled) { if (enabled) classes.add(key); else classes.delete(key); }}
  };
}
function byId(id) {
  if (!elements.has(id)) elements.set(id, node());
  return elements.get(id);
}
function button(label, click, cls) {
  return {...node("button", cls, label), click: () => click({stopPropagation() {}})};
}
function icon(name) { return {name}; }
function pressed() {}
function render() { activeButton?.update(); }
function saveFeedback(goal, args) { saved.push(args); }
function setTimeout(callback, delay) {
  assert.equal(delay, 4000);
  assert.equal(delay, CONFIRM_TIMEOUT_MS);
  return currentTimeout = callback;
}
function clearTimeout(callback) { assert.equal(callback, currentTimeout); currentTimeout = undefined; }
"""
        checks = """
const goal = {goal_id: "g1", round_count: 2, session_count: 1, shared_session_goals: [],
  excluded_count: 0, latest_round: {round_id: "r2"}, active_round: {round_id: "r1", exec_generation: 1}};
function show(goal) {
  activeButton = batchExclusion(goal);
  render();
  return activeButton;
}
function escape() { events.keydown({key: "Escape", target: document.activeElement}); }
const exclude = show(goal);
assert.equal(exclude.textContent, "Exclude all rounds");
exclude.click();
assert.equal(saved.length, 0);
assert.equal(exclude.textContent, "Confirm exclude all");
assert(exclude.classList.contains("confirm"));
assert(!isConfirming("exclude", {...goal, round_count: 3}));
assert.equal(document.activeElement, exclude);
assert.equal(exclude.dataset.focus, "exclude");
escape();
assert.equal(exclude.textContent, "Exclude all rounds");
assert(!exclude.classList.contains("confirm"));
assert.equal(exclude.attrs["aria-label"], undefined);
assert.equal(currentTimeout, undefined);
exclude.click();
switchView("analytics");
assert.equal(exclude.textContent, "Exclude all rounds");
exclude.click();
byId("excluded").click();
assert.equal(filter, "excluded");
assert.equal(exclude.textContent, "Exclude all rounds");
exclude.click();
setSnapshot({schema_version: 2, goals: []}, {settingsCurrent: false});
assert.equal(exclude.textContent, "Exclude all rounds");
exclude.click();
currentTimeout();
assert.equal(exclude.textContent, "Exclude all rounds");
exclude.click();
cancel(goal);
assert.equal(exclude.textContent, "Exclude all rounds");
assert(isConfirming("cancel", goal));
exclude.click();
assert(!isConfirming("cancel", goal));
exclude.click();
assert.equal(exclude.textContent, "Exclude all rounds");
assert.deepEqual(saved, [{goal_id: "g1", batch_excluded: true}]);
const include = show({...goal, any_excluded: true, all_excluded: true});
assert.equal(include.textContent, "Include all rounds");
include.click();
assert.equal(include.textContent, "Confirm include all");
include.click();
assert.equal(include.textContent, "Include all rounds");
assert.deepEqual(saved.at(-1), {goal_id: "g1", batch_excluded: false});
const partial = show({...goal, any_excluded: true, excluded_count: 1, round_count: 2});
assert.equal(partial.textContent, "Exclude all rounds");
partial.click();
assert(!isConfirming("exclude", goal));
const archive = goalFooter(goal).children.at(-1);
assert.equal(archive.textContent, "");
assert.equal(archive.children[0].name, "archive");
assert.equal(archive.attrs["aria-label"], "Archive goal");
assert.equal(archiveButton(goal).textContent, "Archive");
archive.click();
assert.equal(currentTimeout, undefined);
assert.deepEqual(saved.at(-1), {goal_id: "g1", archived: true, expected_round_id: "r2"});
const restore = goalFooter({...goal, archived: true}).children.at(-1);
assert.equal(restore.textContent, "");
assert.equal(restore.children[0].name, "restore");
assert.equal(restore.attrs["aria-label"], "Restore goal");
assert.equal(archiveButton({...goal, archived: true}).textContent, "Restore");
restore.click();
assert.deepEqual(saved.at(-1), {goal_id: "g1", archived: false, expected_round_id: "r2"});
assert.equal(saved.length, 4);
assert.equal(goalFooter({...goal, alive: true}).children.length, 1);
byId("archived").click();
assert.deepEqual(monitorRequest(), {limit: 200, archived_only: true});
const filter_counts = {all: 5, archived: 1};
setSnapshot({schema_version: 2, goals: [{...goal, archived: true}], filter_counts}, {settingsCurrent: false});
assert.equal(filterCounts.all, 5);
byId("all").click();
assert.deepEqual(monitorRequest(), {limit: 200});
"""
        subprocess.run(["node"], input=probe + functions + checks, encoding="utf-8", check=True, timeout=10)

    def test_settings_sheet_contract(self):
        elements = {attrs["id"]: (tag, attrs) for tag, attrs in self.document.tags if "id" in attrs}
        self.assertEqual(elements["settings-btn"][0], "button")
        self.assertEqual(elements["settings-btn"][1]["aria-haspopup"], "dialog")
        tag, layer = elements["settings-layer"]
        self.assertEqual(tag, "div")
        self.assertEqual(layer["class"], "sheet-backdrop level-2")
        self.assertEqual(layer["role"], "dialog")
        self.assertEqual(layer["aria-modal"], "true")
        self.assertEqual(layer["aria-label"], "Settings")
        self.assertIn("hidden", layer)
        for id in ("settings-back", "settings-fast", "settings-permission", "policy-mode", "policy-ladder",
                   "save-policy", "reset-policy", "policy-validation", "policy-families"):
            self.assertIn(id, elements)
        self.assertEqual(elements["policy-overrides"][0], "details")
        masthead = self.html.split('<div class="masthead-tools">', 1)[1].split("</header>", 1)[0]
        self.assertIn('id="quota-chip"', masthead)
        self.assertIn('id="settings-btn"', masthead)
        self.assertIn('width="14" height="14"', masthead)
        self.assertRegex(self.html, r"\.masthead-tools \{[^}]*flex-wrap: wrap")
        self.assertRegex(self.html, r"\.chips \{[^}]*flex-wrap: wrap")
        self.assertRegex(self.html, r"#settings-layer \.sheet-header \{[^}]*position: sticky")
        script, = self.document.scripts
        for token in ('call("codex_settings", updates)', "routing_policy: copyPolicy(settingsDraft)",
                      "settingsCurrent: requestSettingsRevision === settingsRevision",
                      'layer === settingsLayer) setSettingsOpen(false)', 'window.scrollTo(0, settingsScroll)'):
            self.assertIn(token, script)

    @unittest.skipUnless(shutil.which("node"), "Node is optional")
    def test_round_and_session_navigation(self):
        script, = self.document.scripts
        functions = "".join(script[script.index(start):script.index(end)] for start, end in [
            ("function setSnapshot(", "function schedule("),
            ("function streamScope(", "async function refresh("),
            ("function roundList(", "function roundPanel("),
            ("function currentRound(", "function historyButton("),
            ("function streamItems(", "function streamPanel("),
            ("function hostTarget(", 'window.addEventListener("message"'),
            ("let sample;", "function demoAnalytics("),
        ])
        probe = """
const assert = require("node:assert/strict");
sample = demoGoals();
const goals = sample.map(demoSummary);
const goal = goals.find(g => g.goal_id === "search");
const [first, last] = goal.rounds;
const selected = goal.goal_id, detailState = {roundId: null, filter: "All"};
const detailView = {querySelectorAll: () => []};
let detail, subView = "", generation = 0, confirmation, filterCounts, analytics, telemetryDir, receivedResult;
const live = g => g.alive;
const refresh = () => {}, render = () => {}, clearConfirm = () => {};
const snapshot = incoming => setSnapshot({schema_version: 2, goals: [], selected_goal: goal,
  goal_detail: incoming}, {detailOnly: true, settingsCurrent: false});
const ids = () => [...new Set(streamItems().map(item => item.round_id))];
let picker;
function node() { return {append() {}}; }
function choiceGroup(label, values, current, choose) {
  picker = {label, values, current, choose};
  return node();
}
const latest = demoDetail(goal);
snapshot(latest);
assert.equal(currentRound(), last);
assert.deepEqual(ids(), [last.round_id]);
assert(currentPrompt().text.includes("Follow-up"));
roundList();
assert.equal(picker.label, "Select a round in this goal");
assert.deepEqual(picker.values, [[first.round_id, "1"], [last.round_id, "2"]]);
assert.equal(picker.current, last.round_id);
picker.choose(picker.values[0][0]);
assert.equal(currentRound(), first);
roundList();
assert.equal(picker.current, first.round_id);
assert.equal(currentPrompt(), undefined);
assert.deepEqual(ids(), []);
snapshot(latest);  // A stale poll cannot reselect the latest round.
assert.equal(currentRound(), first);
assert.deepEqual(ids(), []);
assert.deepEqual(monitorRequest(), {limit: 0, goal_id: selected, include_detail: true, include_archived: true,
  stream_scope: "round", round_id: first.round_id});
snapshot(demoDetail(goal));
assert.equal(currentPrompt().round_id, first.round_id);
assert(!currentPrompt().text.includes("Follow-up"));
assert.deepEqual(ids(), [first.round_id]);
detail.prompts = [{round_id: last.round_id, text: "Wrong prompt"}];
assert.equal(currentPrompt(), undefined);
subView = "session";
assert.equal(monitorRequest().stream_scope, "session");
assert.equal(monitorRequest().round_id, first.round_id);
assert.deepEqual(streamItems(), []);
const session = demoDetail(goal);
snapshot(session);
assert.deepEqual(ids(), [first.round_id, "shortcuts-1"]);
detailState.filter = "Commands";
assert.deepEqual(streamItems().map(m => m.kind), ["round_start", "command", "round_start", "command"]);
assert.deepEqual(streamItems().filter(m => m.kind === "round_start").map(m => [m.task_seq, m.goal_seq]),
  [[1, 1], [2, 1]]);
const target = hostTarget({round_id: first.round_id, stream_scope: "session"},
  {selected_goal: goal, goal_detail: session});
assert.equal(target.goalId, selected);
assert.equal(target.roundId, first.round_id);
assert.equal(target.history, "session");
assert.equal(target.initial, session);
assert.equal(hostTarget({}, {selected_goal: goal, selected_round_id: first.round_id}).roundId, first.round_id);
subView = "goal";
snapshot(demoDetail(goal));
assert.deepEqual(ids(), [first.round_id, last.round_id]);
subView = "session";
selectRound(last.round_id);
snapshot(demoDetail(goal));
assert.deepEqual(ids(), [last.round_id]);
detail = {rounds: [first]};
picker = undefined;
roundList();
assert.equal(picker, undefined);
"""
        subprocess.run(["node"], input=functions + probe, encoding="utf-8", check=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node is optional")
    def test_demo_projection_interactions(self):
        script, = self.document.scripts
        functions = script[script.index("function matches("):script.index("function setSnapshot(")]
        demo = script[script.index("let sample;"):script.index("function demoRefresh(")]
        probe = """
const assert = require("node:assert/strict");
sample = demoGoals();
let all = sample.map(demoSummary);
assert.equal(all.length, 5);
assert.equal(all.filter(g => matches(g, "active")).length, 1);
assert.equal(all.filter(g => matches(g, "unrated")).length, 2);
assert.equal(all.filter(g => matches(g, "excluded")).length, 1);
assert(matches({all_excluded: true}, "excluded"));
assert(!matches({all_excluded: false, any_excluded: false}, "excluded"));
const shared = all.find(g => g.round_count > 1 && g.shared_session_goals.length);
assert.equal(shared.session_count, 2);
assert.equal(shared.shared_session_goals.length, 1);
assert.equal(shared.shared_session_goals[0].stream_key, shared.rounds[0].stream_key);
assert(shared.head_deliverable.orchestrator_review.lesson.includes("filenames"));
const summary = demoAnalytics(all, [
  {enabled: true, slug: "extra", tier: "everyday", allowed_efforts: ["medium", "high"]},
  {enabled: false, slug: "hidden"},
  {enabled: true, slug: "gpt-6.2-sol"}
]);
assert.deepEqual(summary.observations.map(x => [x.kind, x.model, x.effort]), [["untried_model", "extra", "medium, high"]]);
assert.equal(summary.overall.open_count, 2);
assert.equal(summary.overall.total_tokens_known, 18300 + 36700 + 21500 + 98300 + 52600);
const repair = summary.by_bucket_route.find(r => r.work_kind === "fix");
assert.equal(repair.judged_count, 0);
assert.equal(repair.round_count, 2);
assert.equal(repair.fit_counts.underpowered, 1);
assert.equal(repair.pass_rate, null);
assert.equal(repair.rework_rate, null);
assert.deepEqual(summary.by_bucket_route.filter(r => r.work_kind === "implement").map(r => r.judged_count), [1,1]);
const pass = all.find(g => g.head_deliverable?.human_quality === "pass");
const round_id = pass.head_deliverable.round_id;
demoFeedback({round_id, quality: "fail", fail_cause: "spec"});
assert(demoSummary(pass).needs_attention);
assert(pass.head_deliverable.has_conflict);
demoFeedback({round_id, quality: "clear"});
assert.equal(demoSummary(pass).goal_status, "delivered");
assert.equal(pass.head_deliverable.effective_fit, "overkill");
assert.deepEqual(demoAnalytics(sample.map(demoSummary)).observations, []);
demoFeedback({goal_id: shared.goal_id, batch_excluded: true});
assert(demoSummary(shared).all_excluded);
demoFeedback({round_id: shared.rounds[0].round_id, excluded: false});
assert.equal(demoSummary(shared).excluded_count, 1);
assert(matches(demoSummary(shared), "excluded"));
const before = demoAnalytics(sample.map(demoSummary));
assert.equal(before.overall.goal_count, 5);
const action = {goal_id: shared.goal_id, archived: true, expected_round_id: shared.latest_round.round_id};
assert.throws(() => demoFeedback({...action, expected_round_id: shared.rounds[0].round_id}), /newer round/);
demoFeedback(action);
const archived = sample.map(demoSummary).find(g => g.goal_id === shared.goal_id);
assert(matches(archived, "archived"));
assert(!matches(archived, "all"));
assert(!matches(archived, "excluded"));
assert.deepEqual(demoAnalytics(sample.map(demoSummary)), before);
demoFeedback({...action, archived: false});
assert(matches(sample.map(demoSummary).find(g => g.goal_id === shared.goal_id), "excluded"));
"""
        subprocess.run(["node"], input=functions + demo + probe, encoding="utf-8", check=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node is optional")
    def test_demo_policy_ladder_edits_validation_and_snapshot_isolation(self):
        script, = self.document.scripts
        functions = script[script.index("const policyTiers"):script.index("function settingsChanged(")]
        demo = script[script.index("function demoCatalog("):script.index("function demoRefresh(")]
        snapshot = script[script.index("function setSnapshot("):script.index("function schedule(")]
        probe = """
const assert = require("node:assert/strict");
let settingsLoadError = "", settingsBaseVersion = "original";
let demoSettingsData = demoData();
const {settings: original, catalog: initial} = demoSettingsData;
assert.equal(initial.allowed_pair_count, 9);
assert.deepEqual(initial.ordered_ladder.map(({family, effort}) => family + " " + effort), [
  "luna max", "sol medium", "sol high", "sol xhigh", "astra medium", "astra high", "astra xhigh", "astra max", "astra ultra"
]);
assert.equal(initial.families.find(f => f.family === "terra").enabled, false);
const all = switchPolicyMode(original.routing_policy, "all", initial.families);
assert.equal(policyLadder(all, initial.models).length, 17);
assert.equal(policyKey(switchPolicyMode(all, "allowlist", initial.families)), policyKey(original.routing_policy));
const seeded = switchPolicyMode(copyPolicy(), "allowlist", initial.families);
assert.equal(policyLadder(seeded, initial.models).length, 17);
const previous = {...initial.models[2], slug: "gpt-6.2-astra", standby: true};
const exact = editRule(original.routing_policy, "models", previous.slug, ["medium"], true);
assert.deepEqual(allowedEfforts(previous, original.routing_policy), []);
assert.deepEqual(allowedEfforts(previous, exact), ["medium"]);
assert.deepEqual(editRule(exact, "models", previous.slug, [], true), original.routing_policy);
assert.deepEqual(editRule(exact, "models", previous.slug, null), original.routing_policy);
assert.deepEqual(allowedEfforts(previous, all), []);
const peers = policyLadder(exact, [initial.models[2], previous], ["medium","high","xhigh","max","ultra"]);
assert.deepEqual(peers.slice(0, 3).map(p => p.effort), ["medium", "medium", "high"]);
let settingsDraft = copyPolicy(original.routing_policy);
settingsDraft.models["gpt-6-luna"] = [];
settingsDraft.families.sol.push("max");
settingsDraft.families.future = ["max"];
assert.equal(policyLadder(settingsDraft, initial.models).length, 9);
assert(!policyLadder(settingsDraft, initial.models).some(pair => pair.family === "luna"));
assert.deepEqual(original.routing_policy.models, {});
let settings = original, catalog = initial, quota, goals, filterCounts, analytics, receivedResult, telemetryDir;
const live = () => false;
const selected = "", confirmation = null;
let settingsBusy = false;
function render() {}
const external = {...original, fast_mode: true, routing_policy: all};
assert(setSnapshot({schema_version: 2, goals: [], settings: external, catalog: {...initial, policy_version: "updated"}}));
assert.equal(settingsBaseVersion, "original");
assert.equal(catalog.policy_version, "updated");
assert.equal(settings.routing_policy.mode, "all");
assert.equal(settingsDraft.mode, "allowlist");
assert.deepEqual(settingsDraft.models["gpt-6-luna"], []);
setSnapshot({schema_version: 2, goals: [], settings: original}, {settingsCurrent: false});
assert.equal(settings, external);
assert(demoSettingsCall({routing_policy: {mode: "allowlist", families: {}, models: {}}}).isError);
assert.equal(demoSettingsData.catalog.allowed_pair_count, 9);
assert.equal(demoSettingsCall({fast_mode: true, permission_mode: "read_only"}).isError, false);
assert.equal(demoSettingsData.settings.routing_policy, original.routing_policy);
const result = demoSettingsCall({routing_policy: settingsDraft});
assert.equal(result.structuredContent.settings.fast_mode, true);
assert.equal(result.structuredContent.settings.permission_mode, "read_only");
assert.equal(result.structuredContent.catalog.models[0].enabled, false);
assert.equal(result.structuredContent.catalog.families.at(-1).family, "future");
assert.equal(demoSettingsCall({}).structuredContent.settings.routing_policy, settingsDraft);
settingsDraft = copyPolicy(settings.routing_policy);
setSnapshot({schema_version: 2, goals: [], settings: original, catalog: {...initial, policy_version: "latest"}});
assert.equal(settingsBaseVersion, "latest");
assert.equal(policyKey(settingsDraft), policyKey(original.routing_policy));
setSnapshot({schema_version: 2, goals: [], settings: null, settings_error: "Invalid policy"});
assert.equal(settingsLoadError, "Invalid policy");
assert.equal(settings, null);
"""
        subprocess.run(["node"], input=functions + demo + snapshot + probe, encoding="utf-8", check=True, timeout=10)
