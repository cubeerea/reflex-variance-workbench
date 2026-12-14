"""Retail Settlement Reconciliation: UI.

Three tabs: the HITL reconciliation queue, the adversarial eval harness, and the
immutable audit trail. Dense, dark, keyboard-friendly, Radix primitives only.
"""

from __future__ import annotations

import reflex as rx

from .state import AuditView, CitationView, EvalRow, Metric, RowView, WorkbenchState as S

MONO = "'JetBrains Mono', 'SF Mono', ui-monospace, Menlo, monospace"

STATUS_COLOR = {
    "auto_matched": "green",
    "auto_resolved": "green",
    "needs_review": "amber",
    "blocked_invariant": "red",
    "approved": "teal",
    "overridden": "violet",
    "rejected": "gray",
}


def status_badge(status) -> rx.Component:
    return rx.match(
        status,
        *[(k, rx.badge(k.replace("_", " "), color_scheme=c, variant="soft", radius="full",
                       size="1")) for k, c in STATUS_COLOR.items()],
        rx.badge(status, variant="soft", size="1"),
    )


def code_badge(code, color: str = "red") -> rx.Component:
    return rx.badge(code, color_scheme=color, variant="outline", size="1",
                    font_family=MONO, font_size="10px")


def flag_badge(code) -> rx.Component:
    return rx.badge(
        code,
        color_scheme=rx.cond(
            (code == "UOM_NORMALIZED") | (code == "PROMO_VALIDATED")
            | (code == "ROUNDING_WITHIN_TOLERANCE") | (code == "SKU_ALIAS_RESOLVED")
            | (code == "FREIGHT_WITHIN_CAP"), "gray", "amber"),
        variant="surface", size="1", font_family=MONO, font_size="10px",
    )


def section_label(text: str) -> rx.Component:
    return rx.text(text, size="1", weight="medium", color_scheme="gray",
                   style={"text_transform": "uppercase", "letter_spacing": "0.06em"})


# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------
PRODUCT_NAME = "Retail Settlement Reconciliation"
CONTROL_H = "var(--space-6)"  # 32px: the height of a size-2 segmented control


def tab_trigger(label: str, value: str, icon: str) -> rx.Component:
    return rx.tabs.trigger(rx.hstack(rx.icon(icon, size=14), rx.text(label), spacing="2",
                                     align="center", white_space="nowrap"),
                           value=value, height="100%")


def judge_pill() -> rx.Component:
    """Judge mode as a status pill: a coloured dot says at a glance whether rows
    are judged live (green), from recordings (blue) or by the offline stub (amber)."""
    dot = rx.cond(S.judge_label.contains("live"), rx.color("green", 9),
                  rx.cond(S.judge_label.contains("replay"), rx.color("blue", 9),
                          rx.color("amber", 9)))
    return rx.tooltip(
        rx.hstack(
            rx.box(width="7px", height="7px", border_radius="50%", background=dot,
                   flex_shrink="0"),
            rx.text("Judge", size="1", color_scheme="gray"),
            rx.text(S.judge_label, size="1", font_family=MONO, white_space="nowrap"),
            align="center", spacing="2", height=CONTROL_H, padding_x="10px",
            border=f"1px solid {rx.color('gray', 5)}", border_radius="var(--radius-2)",
            background=rx.color("gray", 2),
        ),
        content="Tier 2 LLM judge. live = Claude API, replay = recorded responses, "
                "stub = offline baseline (no API key).",
    )


def role_switch() -> rx.Component:
    return rx.hstack(
        rx.text(S.role_limit, size="1", color_scheme="gray", white_space="nowrap",
                style={"@media (max-width: 1360px)": {"display": "none"}}),
        rx.tooltip(
            rx.segmented_control.root(
                rx.segmented_control.item("Junior Analyst", value="junior_analyst"),
                rx.segmented_control.item("Finance Manager", value="finance_manager"),
                value=S.role, on_change=S.set_role, size="2",
            ),
            content="Acting role. " + S.role_limit + ".",
        ),
        align="center", spacing="3",
    )


def header() -> rx.Component:
    return rx.hstack(
        rx.hstack(
            rx.center(rx.icon("git-compare-arrows", size=16), width="28px", height="28px",
                      border_radius="var(--radius-2)", background=rx.color("accent", 9),
                      color="white", flex_shrink="0"),
            rx.text(PRODUCT_NAME, weight="bold", size="3", white_space="nowrap"),
            align="center", spacing="3", flex_shrink="0",
        ),
        rx.tabs.list(
            tab_trigger("Workbench", "workbench", "layout-list"),
            tab_trigger("Evals", "evals", "flask-conical"),
            tab_trigger("Audit trail", "audit", "scroll-text"),
            size="2", height="100%", flex_shrink="0", margin_left="12px",
            style={"box_shadow": "none"},
        ),
        rx.spacer(),
        rx.hstack(judge_pill(), rx.separator(orientation="vertical", size="1"), role_switch(),
                  align="center", spacing="3", flex_shrink="0"),
        width="100%", align="center", padding_x="20px", height="56px",
        border_bottom=f"1px solid {rx.color('gray', 4)}",
        background=rx.color("gray", 1), position="sticky", top="0", z_index="10",
    )


# ---------------------------------------------------------------------------
# Tab 1 — workbench
# ---------------------------------------------------------------------------
def kpi(label: str, value, hint, icon: str) -> rx.Component:
    return rx.card(
        rx.vstack(
            rx.hstack(rx.icon(icon, size=14, color=rx.color("gray", 10)), section_label(label),
                      align="center", spacing="2"),
            rx.text(value, size="6", weight="bold", font_family=MONO),
            rx.text(hint, size="1", color_scheme="gray"),
            spacing="1",
        ),
        size="1", width="100%",
    )


def kpi_strip() -> rx.Component:
    return rx.grid(
        kpi("Total reconciled", S.kpi_reconciled, "auto-resolved + human-resolved ERP value",
            "circle-check"),
        kpi("Unresolved exposure", S.kpi_unresolved, "open review + blocked rows",
            "triangle-alert"),
        kpi("Deterministic block rate", S.kpi_block_rate, "rows stopped by Tier 1, no LLM call",
            "shield"),
        kpi("Judge precision · golden set", S.kpi_judge_precision, S.kpi_judge_hint,
            "target"),
        columns="4", spacing="3", width="100%",
    )


def filter_item(label: str, value: str) -> rx.Component:
    return rx.segmented_control.item(
        rx.hstack(rx.text(label), rx.text(S.counts[value].to_string(), color_scheme="gray",
                                          font_family=MONO), spacing="1"),
        value=value,
    )


def toolbar() -> rx.Component:
    return rx.vstack(
        rx.hstack(
            rx.segmented_control.root(
                filter_item("All", "all"),
                filter_item("Blocked", "blocked_invariant"),
                filter_item("Needs review", "needs_review"),
                filter_item("Resolved", "resolved"),
                value=S.status_filter, on_change=S.set_status_filter, size="1",
            ),
            rx.spacer(),
            rx.upload.root(
                rx.button(rx.icon("upload", size=14), "Upload feeds", variant="soft",
                          color_scheme="gray", size="1"),
                id="feeds", multiple=True, max_files=3,
                accept={"text/csv": [".csv"], "application/json": [".json"]},
                on_drop=S.handle_upload(rx.upload_files(upload_id="feeds")),
                border="none", padding="0",
            ),
            rx.button(rx.cond(S.processing, rx.spinner(size="1"), rx.icon("play", size=14)),
                      "Run reconciliation", on_click=S.run_reconciliation,
                      disabled=S.processing, size="1"),
            rx.alert_dialog.root(
                rx.alert_dialog.trigger(
                    rx.icon_button(rx.icon("rotate-ccw", size=14), variant="ghost",
                                   color_scheme="gray", size="1")),
                rx.alert_dialog.content(
                    rx.alert_dialog.title("Reset demo?"),
                    rx.alert_dialog.description(
                        "Archives every batch and row so the sample feeds can be ingested "
                        "fresh. Nothing is deleted and the audit log is retained."),
                    rx.hstack(
                        rx.alert_dialog.cancel(rx.button("Cancel", variant="soft",
                                                         color_scheme="gray")),
                        rx.alert_dialog.action(rx.button("Archive & reset", color_scheme="red",
                                                         on_click=S.reset_demo)),
                        justify="end", spacing="2", margin_top="12px",
                    ),
                ),
            ),
            width="100%", align="center", spacing="2",
        ),
        rx.cond(
            S.processing,
            rx.hstack(rx.text(S.progress_phase, size="1", color_scheme="gray",
                              white_space="nowrap"),
                      rx.progress(value=S.progress_pct, width="100%", size="1"),
                      rx.text(S.progress.to_string() + "/" + S.progress_total.to_string(),
                              size="1", font_family=MONO, color_scheme="gray"),
                      width="100%", align="center"),
            rx.text(S.batch_label, size="1", color_scheme="gray"),
        ),
        width="100%", spacing="2",
    )


def th(text: str, align: str = "left") -> rx.Component:
    return rx.table.column_header_cell(
        rx.text(text, size="1", weight="medium", color_scheme="gray"),
        text_align=align, white_space="nowrap")


def num_cell(v) -> rx.Component:
    return rx.table.cell(rx.text(v, size="1", font_family=MONO), text_align="right",
                         white_space="nowrap")


def queue_row(r: RowView) -> rx.Component:
    return rx.table.row(
        rx.table.cell(rx.vstack(
            rx.text(r.case_id, size="1", weight="bold", font_family=MONO),
            rx.text(r.title, size="1", color_scheme="gray", max_width="220px", truncate=True),
            spacing="0")),
        rx.table.cell(rx.vstack(rx.text(r.retailer, size="1"),
                                rx.text(r.sku + " · " + r.po, size="1", color_scheme="gray",
                                        font_family=MONO),
                                spacing="0")),
        num_cell(r.erp_total),
        num_cell(r.pos_settled),
        num_cell(r.deductions),
        num_cell(r.exposure),
        rx.table.cell(status_badge(r.status)),
        rx.table.cell(rx.flex(
            rx.foreach(r.violations, lambda v: code_badge(v)),
            rx.foreach(r.flags, flag_badge),
            wrap="wrap", gap="4px", max_width="300px")),
        rx.table.cell(rx.hstack(
            rx.text(r.action, size="1", white_space="nowrap"),
            rx.cond(r.confidence != "",
                    rx.badge(r.confidence, variant="soft", color_scheme="gray", size="1",
                             font_family=MONO)),
            rx.cond(r.action_source == "tier2",
                    rx.tooltip(rx.icon("sparkles", size=12, color=rx.color("violet", 10)),
                               content="Proposed by the LLM judge")),
            rx.cond(r.exported, rx.tooltip(rx.icon("flask-conical", size=12),
                                           content="Exported to golden dataset")),
            spacing="1", align="center")),
        on_click=S.select_row(r.id),
        cursor="pointer",
        _hover={"background": rx.color("gray", 3)},
    )


def pager(label, page, page_count, on_prev, on_next) -> rx.Component:  # noqa: ANN001
    return rx.cond(
        page_count > 1,
        rx.hstack(
            rx.text(label, size="1", color_scheme="gray", font_family=MONO),
            rx.icon_button(rx.icon("chevron-left", size=14), on_click=on_prev,
                           disabled=page <= 0, variant="soft", color_scheme="gray", size="1",
                           aria_label="Previous page"),
            rx.text((page + 1).to_string() + " / " + page_count.to_string(), size="1",
                    font_family=MONO),
            rx.icon_button(rx.icon("chevron-right", size=14), on_click=on_next,
                           disabled=page >= page_count - 1, variant="soft", color_scheme="gray",
                           size="1", aria_label="Next page"),
            justify="end", align="center", spacing="2", width="100%",
        ),
    )


def queue_table() -> rx.Component:
    return rx.cond(
        S.rows.length() > 0,
        rx.box(
            rx.table.root(
                rx.table.header(rx.table.row(
                    th("Case"), th("Retailer / SKU / PO"), th("ERP invoice", "right"),
                    th("POS settled", "right"), th("Deductions", "right"),
                    th("Exposure", "right"), th("Status"), th("Invariants & signals"),
                    th("Proposal"))),
                rx.table.body(rx.foreach(S.rows, queue_row)),
                size="1", variant="ghost", width="100%",
            ),
            rx.box(pager(S.page_label, S.page, S.page_count, S.prev_page, S.next_page),
                   padding="6px 8px"),
            width="100%", overflow_x="auto",
            border=f"1px solid {rx.color('gray', 4)}", border_radius="8px",
        ),
        rx.center(
            rx.vstack(
                rx.icon("inbox", size=28, color=rx.color("gray", 8)),
                rx.text("Queue is empty", weight="medium"),
                rx.text("Run reconciliation on the sample ERP + POS + promo feeds, or upload "
                        "your own.", size="2", color_scheme="gray"),
                align="center", spacing="2",
            ),
            padding="48px", width="100%",
            border=f"1px dashed {rx.color('gray', 5)}", border_radius="8px",
        ),
    )


def json_panel(title: str, icon: str, body) -> rx.Component:
    return rx.vstack(
        rx.hstack(rx.icon(icon, size=13), section_label(title), align="center", spacing="2"),
        rx.box(
            rx.el.pre(body, style={"font_family": MONO, "font_size": "11px", "margin": "0",
                                   "white_space": "pre-wrap", "word_break": "break-word"}),
            background=rx.color("gray", 2), border=f"1px solid {rx.color('gray', 4)}",
            border_radius="6px", padding="10px", width="100%", max_height="300px",
            overflow_y="auto",
        ),
        width="100%", spacing="1",
    )


def citation_row(c: CitationView) -> rx.Component:
    return rx.table.row(
        rx.table.cell(rx.cond(c.verified, rx.icon("circle-check", size=14, color=rx.color("green", 10)),
                              rx.icon("circle-x", size=14, color=rx.color("red", 10)))),
        rx.table.cell(rx.text(c.field, size="1", font_family=MONO)),
        rx.table.cell(rx.text(c.quoted, size="1", font_family=MONO)),
        rx.table.cell(rx.cond(c.verified, rx.text("matches", size="1", color_scheme="gray"),
                              rx.text("actual: " + c.actual, size="1", color_scheme="red",
                                      font_family=MONO))),
    )


def judge_panel() -> rx.Component:
    return rx.cond(
        S.sel.action_source == "tier2",
        rx.vstack(
            rx.hstack(rx.icon("sparkles", size=13), section_label("Tier 2 · LLM judge"),
                      rx.badge(S.sel.judge_mode, size="1", variant="surface", color_scheme="gray",
                               font_family=MONO),
                      align="center", spacing="2"),
            rx.hstack(
                rx.vstack(rx.text("Proposed action", size="1", color_scheme="gray"),
                          rx.text(S.sel.action, weight="bold", size="2"), spacing="0"),
                rx.vstack(rx.text("Confidence", size="1", color_scheme="gray"),
                          rx.text(S.sel.confidence, weight="bold", size="2", font_family=MONO),
                          spacing="0"),
                rx.vstack(rx.text("Adjustment", size="1", color_scheme="gray"),
                          rx.text(S.sel_adjustment, weight="bold", size="2", font_family=MONO),
                          spacing="0"),
                spacing="6",
            ),
            rx.text(S.sel_rationale, size="2"),
            rx.table.root(
                rx.table.header(rx.table.row(th(""), th("Cited field"), th("Quoted"), th("Check"))),
                rx.table.body(rx.foreach(S.sel_citations, citation_row)),
                size="1", variant="surface", width="100%",
            ),
            width="100%", spacing="2", padding="12px",
            border=f"1px solid {rx.color('violet', 5)}", border_radius="8px",
            background=rx.color("violet", 2),
        ),
        rx.callout(
            rx.cond(S.sel.status == "blocked_invariant",
                    "Blocked by Tier 1. The LLM judge was never called for this row.",
                    "Decided deterministically by Tier 1. No LLM call needed."),
            icon="shield-check", color_scheme="gray", size="1", width="100%",
        ),
    )


def action_controls() -> rx.Component:
    return rx.vstack(
        section_label("Human decision"),
        rx.cond(
            S.sel_is_open,
            rx.vstack(
                rx.cond(
                    S.sel_is_auto,
                    rx.callout(
                        rx.text("Resolved automatically → ", S.sel.action,
                                ". No action needed; override below only to reverse it."),
                        icon="zap", color_scheme="green", size="1", width="100%",
                    ),
                ),
                rx.cond(
                    S.sel_can_approve,
                    rx.hstack(
                        rx.button(rx.icon("check", size=14), "Approve proposal",
                                  on_click=S.approve_selected, color_scheme="green", size="2"),
                        rx.text("as " + S.role_label + " · " + S.role_limit + " · exposure "
                                + S.sel.exposure, size="1", color_scheme="gray"),
                        align="center", spacing="3",
                    ),
                ),
                rx.hstack(
                    rx.select(S.sel_actions, value=S.override_action,
                              on_change=S.set_override_action, size="2"),
                    rx.button(rx.icon("pencil", size=14), "Override & reclassify",
                              on_click=S.override_selected, variant="soft", color_scheme="violet",
                              size="2", disabled=S.override_reason.length() < 10),
                    spacing="2", width="100%",
                ),
                rx.text_area(placeholder="Override reason (required, at least 10 characters). "
                                         "This is written to the immutable audit log.",
                             value=S.override_reason, on_change=S.set_override_reason,
                             size="2", width="100%", rows="2"),
                width="100%", spacing="2",
            ),
            rx.callout(
                rx.text("Resolved: ", S.sel.status, " → ", S.sel.action, " by ",
                        S.sel_resolved_by, "."),
                icon="lock", color_scheme="teal", size="1", width="100%",
            ),
        ),
        rx.button(rx.icon("flask-conical", size=14),
                  rx.cond(S.sel.exported, "Re-export to eval dataset", "Export case to eval dataset"),
                  on_click=S.export_selected, variant="outline", color_scheme="gray", size="2",
                  disabled=~S.sel_is_resolved),
        rx.text("Exports the human-labelled row to tests/evals/golden_dataset.jsonl. CI then "
                "asserts it on every commit.", size="1", color_scheme="gray"),
        width="100%", spacing="2",
    )


def drawer() -> rx.Component:
    return rx.drawer.root(
        rx.drawer.overlay(z_index="20", background="rgba(0,0,0,0.45)"),
        rx.drawer.portal(
            rx.drawer.content(
                rx.vstack(
                    rx.hstack(
                        rx.vstack(
                            rx.hstack(rx.text(S.sel.case_id, weight="bold", font_family=MONO),
                                      status_badge(S.sel.status), align="center", spacing="2"),
                            rx.text(S.sel_description, size="2", color_scheme="gray"),
                            spacing="1",
                        ),
                        rx.spacer(),
                        rx.drawer.close(rx.icon_button(rx.icon("x", size=16), variant="ghost",
                                                       color_scheme="gray")),
                        width="100%", align="start",
                    ),
                    rx.grid(
                        rx.vstack(rx.text("ERP invoice", size="1", color_scheme="gray"),
                                  rx.text(S.sel.erp_total, font_family=MONO, weight="bold")),
                        rx.vstack(rx.text("POS settled", size="1", color_scheme="gray"),
                                  rx.text(S.sel.pos_settled, font_family=MONO, weight="bold")),
                        rx.vstack(rx.text("Deductions", size="1", color_scheme="gray"),
                                  rx.text(S.sel.deductions, font_family=MONO, weight="bold")),
                        rx.vstack(rx.text("Unexplained", size="1", color_scheme="gray"),
                                  rx.text(S.sel.net_variance, font_family=MONO, weight="bold")),
                        rx.vstack(rx.text("Exposure", size="1", color_scheme="gray"),
                                  rx.text(S.sel.exposure, font_family=MONO, weight="bold")),
                        columns="5", spacing="3", width="100%",
                    ),
                    rx.vstack(
                        rx.hstack(rx.icon("shield", size=13), section_label("Tier 1 · deterministic gate"),
                                  align="center", spacing="2"),
                        rx.flex(rx.foreach(S.sel.violations, lambda v: code_badge(v)),
                                rx.foreach(S.sel.flags, flag_badge), wrap="wrap", gap="4px"),
                        rx.vstack(rx.foreach(S.sel_notes, lambda n: rx.text(
                            "• " + n, size="1", font_family=MONO, color_scheme="gray")),
                                  spacing="0"),
                        width="100%", spacing="2",
                    ),
                    rx.grid(
                        json_panel("ERP shipment", "warehouse", S.sel_erp),
                        json_panel("POS settlement", "receipt", S.sel_pos),
                        json_panel("Promo / deductions / terms", "tags", S.sel_promo),
                        columns="3", spacing="3", width="100%",
                    ),
                    judge_panel(),
                    rx.separator(),
                    action_controls(),
                    spacing="4", width="100%",
                ),
                top="0", right="0", height="100%", width="min(1100px, 96vw)",
                padding="20px", overflow_y="auto", background=rx.color("gray", 1),
                border_left=f"1px solid {rx.color('gray', 5)}", z_index="30",
            ),
        ),
        open=S.drawer_open, on_open_change=S.set_drawer_open, direction="right",
    )


def workbench_tab() -> rx.Component:
    return rx.vstack(kpi_strip(), toolbar(), queue_table(), drawer(), spacing="4", width="100%")


# ---------------------------------------------------------------------------
# Tab 2 — eval harness
# ---------------------------------------------------------------------------
def metric_card(m: Metric) -> rx.Component:
    return rx.card(rx.vstack(
        section_label(m.label),
        rx.text(m.value, size="5", weight="bold", font_family=MONO),
        rx.text(m.hint, size="1", color_scheme="gray"),
        spacing="1"), size="1")


def eval_row(r: EvalRow) -> rx.Component:
    return rx.table.row(
        rx.table.cell(rx.cond(r.passed,
                              rx.badge("PASS", color_scheme="green", size="1", variant="soft"),
                              rx.tooltip(rx.badge("FAIL", color_scheme="red", size="1"),
                                         content=r.reasons))),
        rx.table.cell(rx.vstack(rx.text(r.case_id, size="1", weight="bold", font_family=MONO),
                                rx.text(r.variant, size="1", color_scheme="gray"), spacing="0")),
        rx.table.cell(rx.text(r.category, size="1")),
        rx.table.cell(status_badge(r.expected)),
        rx.table.cell(status_badge(r.actual)),
        rx.table.cell(rx.text(r.expected_action, size="1", font_family=MONO)),
        rx.table.cell(rx.text(r.actual_action, size="1", font_family=MONO)),
        rx.table.cell(rx.text(r.violations, size="1", font_family=MONO, color_scheme="red")),
        rx.table.cell(rx.text(r.judge_mode, size="1", color_scheme="gray")),
        rx.table.cell(rx.text(r.confidence, size="1", font_family=MONO)),
        rx.table.cell(rx.text(r.cost, size="1", font_family=MONO)),
        rx.table.cell(rx.text(r.latency, size="1", font_family=MONO)),
    )


def eval_tab() -> rx.Component:
    return rx.vstack(
        rx.hstack(
            rx.vstack(
                rx.text("Adversarial evals", weight="bold", size="4"),
                rx.text("20 adversarial cases, plus every human-corrected case exported to "
                        "tests/evals/golden_dataset.jsonl, run against the live engine. "
                        "CI runs the same suite with pytest.", size="2", color_scheme="gray"),
                spacing="1",
            ),
            rx.spacer(),
            rx.cond(S.eval_rows.length() > 0,
                    rx.button(rx.cond(S.eval_running, rx.spinner(size="1"),
                                      rx.icon("play", size=14)),
                              "Run eval suite", on_click=S.run_evals, disabled=S.eval_running)),
            width="100%", align="center",
        ),
        rx.cond(S.eval_summary != "",
                rx.callout(S.eval_summary, icon="flask-conical", size="1", width="100%",
                           color_scheme=rx.cond(S.eval_summary.contains("stub"), "amber", "violet"))),
        rx.cond(S.eval_rows.length() > 0, eval_results(), eval_empty()),
        spacing="3", width="100%",
    )


def eval_empty() -> rx.Component:
    return rx.center(
        rx.vstack(
            rx.icon("flask-conical", size=28, color=rx.color("gray", 8)),
            rx.text("No eval run yet", weight="medium"),
            rx.text("Run the suite to score Tier 1 gates and the Tier 2 judge against the "
                    "golden dataset: precision, recall, cost and latency per case.",
                    size="2", color_scheme="gray", text_align="center", max_width="460px"),
            rx.button(rx.cond(S.eval_running, rx.spinner(size="1"), rx.icon("play", size=14)),
                      "Run eval suite", on_click=S.run_evals, disabled=S.eval_running,
                      margin_top="8px"),
            align="center", spacing="2",
        ),
        padding="56px", width="100%",
        border=f"1px dashed {rx.color('gray', 5)}", border_radius="8px",
    )


def eval_results() -> rx.Component:
    return rx.vstack(
        section_label("Verification quality"),
        rx.grid(rx.foreach(S.eval_metrics, metric_card), columns="4", spacing="3", width="100%"),
        section_label("Cost & latency"),
        rx.grid(rx.foreach(S.eval_cost, metric_card), columns="4", spacing="3", width="100%"),
        rx.box(
            rx.table.root(
                rx.table.header(rx.table.row(
                    th(""), th("Case"), th("Category"), th("Expected"), th("Actual"),
                    th("Expected action"), th("Actual action"), th("Violations"), th("Judge"),
                    th("Conf."), th("Cost"), th("Latency"))),
                rx.table.body(rx.foreach(S.eval_rows, eval_row)),
                size="1", variant="ghost", width="100%",
            ),
            width="100%", overflow_x="auto",
            border=f"1px solid {rx.color('gray', 4)}", border_radius="8px",
        ),
        spacing="3", width="100%",
    )


# ---------------------------------------------------------------------------
# Tab 3 — audit trail
# ---------------------------------------------------------------------------
ACTION_COLOR = {
    "RBAC_DENIED": "red", "ACTION_DENIED": "red", "TIER1_BLOCKED": "red",
    "APPROVED_PROPOSAL": "green", "TIER1_AUTO_MATCHED": "green",
    "OVERRIDE_RECLASSIFIED": "violet", "TIER2_JUDGED": "amber",
    "EXPORTED_TO_GOLDEN": "blue", "ROLE_SWITCH": "gray", "DEMO_RESET": "gray",
}


def audit_row(a: AuditView) -> rx.Component:
    return rx.table.row(
        rx.table.cell(rx.text(a.id, size="1", font_family=MONO, color_scheme="gray")),
        rx.table.cell(rx.text(a.ts, size="1", font_family=MONO, white_space="nowrap")),
        rx.table.cell(rx.text(a.actor, size="1")),
        rx.table.cell(rx.match(a.action,
                               *[(k, rx.badge(k, color_scheme=c, size="1", variant="soft",
                                              font_family=MONO)) for k, c in ACTION_COLOR.items()],
                               rx.badge(a.action, size="1", variant="soft", font_family=MONO))),
        rx.table.cell(rx.text(a.record, size="1", font_family=MONO)),
        rx.table.cell(rx.text(a.transition, size="1", font_family=MONO, white_space="nowrap")),
        rx.table.cell(rx.text(a.reason, size="1", max_width="220px")),
        rx.table.cell(rx.text(a.detail, size="1", font_family=MONO, color_scheme="gray",
                              max_width="360px", truncate=True, title=a.detail)),
        rx.table.cell(rx.text(a.hash, size="1", font_family=MONO, color_scheme="gray")),
    )


def audit_tab() -> rx.Component:
    return rx.vstack(
        rx.hstack(
            rx.vstack(
                rx.text("Immutable audit trail", weight="bold", size="4"),
                rx.text("Append-only. Every state transition, RBAC denial and override is "
                        "SHA-256 hash-chained to the entry before it.", size="2",
                        color_scheme="gray"),
                spacing="1",
            ),
            rx.spacer(),
            rx.button(rx.icon("download", size=14), "Export CSV", on_click=S.download_audit_csv,
                      variant="soft", color_scheme="gray"),
            width="100%", align="center",
        ),
        rx.callout(S.chain_msg, icon=rx.cond(S.chain_ok, "shield-check", "shield-alert"),
                   color_scheme=rx.cond(S.chain_ok, "green", "red"), size="1", width="100%"),
        rx.box(
            rx.table.root(
                rx.table.header(rx.table.row(
                    th("#"), th("Timestamp (UTC)"), th("Actor"), th("Action"), th("Record"),
                    th("Transition"), th("Override reason"), th("Detail"), th("Hash"))),
                rx.table.body(rx.foreach(S.audit_rows, audit_row)),
                size="1", variant="ghost", width="100%",
            ),
            rx.box(pager(S.audit_page_label, S.audit_page, S.audit_page_count,
                         S.prev_audit_page, S.next_audit_page), padding="6px 8px"),
            width="100%", overflow_x="auto",
            border=f"1px solid {rx.color('gray', 4)}", border_radius="8px",
        ),
        spacing="3", width="100%",
    )


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------
def index() -> rx.Component:
    # The tabs root wraps the whole page so the tab list can live in the header bar.
    return rx.tabs.root(
        header(),
        rx.box(
            rx.tabs.content(workbench_tab(), value="workbench"),
            rx.tabs.content(eval_tab(), value="evals"),
            rx.tabs.content(audit_tab(), value="audit"),
            padding="20px 20px 48px", max_width="1600px", margin="0 auto",
        ),
        default_value="workbench", width="100%", min_height="100vh",
        background=rx.color("gray", 1),
    )


app = rx.App(
    style={"font_family": "Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif"},
    stylesheets=["https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700"
                 "&family=JetBrains+Mono:wght@400;600&display=swap"],
)
app.add_page(index, title=PRODUCT_NAME, on_load=S.on_load)
