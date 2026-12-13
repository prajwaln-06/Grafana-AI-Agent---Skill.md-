from app import validator

REF = "references/node-exporter/cpu.md"
OVERVIEW_REF = "references/node-exporter/overview.md"
KNOWN_REFS = {REF, OVERVIEW_REF}
KNOWN_METRICS = {"node_load1", "node_cpu_seconds_total"}
KNOWN_DS = {"prometheus"}


def _ok_entry(**overrides):
    entry = {
        "status": "ok",
        "reference_used": REF,
        "measurement_used": {"type": "raw_metric", "name": "node_load1", "source_metrics": []},
        "data_source": "prometheus",
        "query": "node_load1",
        "time_range": {"from": "now-1h", "to": "now", "step": "60s"},
        "explanation": "test",
    }
    entry.update(overrides)
    return entry


def _validate(entry, labels_by_metric=None, label_values_by_metric=None):
    contract = {"mode": "single", **entry}
    return validator.validate_contract(
        contract, known_metrics=KNOWN_METRICS, labels_by_metric=labels_by_metric or {},
        label_values_by_metric=label_values_by_metric or {},
        known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
    )


# ---- structural / top-level shape ------------------------------------------------


def test_missing_mode_fails():
    r = validator.validate_contract({"status": "ok"})
    assert not r.passed and "mode" in r.reason


def test_invalid_mode_value_fails():
    r = validator.validate_contract({"mode": "sideways", "status": "ok"})
    assert not r.passed


def test_multi_with_fewer_than_two_results_fails():
    r = validator.validate_contract({"mode": "multi", "results": [_ok_entry()], "synthesis": None},
                                     known_metrics=KNOWN_METRICS, known_references=KNOWN_REFS,
                                     known_datasources=KNOWN_DS)
    assert not r.passed and "2+" in r.reason


def test_multi_missing_synthesis_key_fails():
    r = validator.validate_contract({"mode": "multi", "results": [_ok_entry(), _ok_entry()]},
                                     known_metrics=KNOWN_METRICS, known_references=KNOWN_REFS,
                                     known_datasources=KNOWN_DS)
    assert not r.passed and "synthesis" in r.reason


def test_multi_with_two_valid_entries_passes():
    r = validator.validate_contract(
        {"mode": "multi", "results": [_ok_entry(), {"status": "unmapped", "explanation": "no logs domain"}],
         "synthesis": None},
        known_metrics=KNOWN_METRICS, known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
    )
    assert r.passed, r.reason


def test_unknown_status_fails():
    r = _validate({"status": "definitely_not_a_real_status", "explanation": "x"})
    assert not r.passed and "Unknown status" in r.reason


# ---- ok / panic_mode_best_effort ------------------------------------------------


def test_valid_ok_entry_passes():
    r = _validate(_ok_entry(), labels_by_metric={"node_load1": ["instance", "job"]})
    assert r.passed, r.reason


def test_ok_entry_missing_required_field_fails():
    entry = _ok_entry()
    del entry["explanation"]
    r = _validate(entry)
    assert not r.passed and "explanation" in r.reason


def test_panic_mode_without_caveat_fails():
    entry = _ok_entry(status="panic_mode_best_effort")
    r = _validate(entry)
    assert not r.passed and "caveat" in r.reason


def test_panic_mode_with_caveat_passes():
    entry = _ok_entry(status="panic_mode_best_effort", caveat="interpreted broadly")
    r = _validate(entry, labels_by_metric={"node_load1": []})
    assert r.passed, r.reason


def test_reference_used_not_in_known_references_fails():
    entry = _ok_entry(reference_used="references/node-exporter/made-up.md")
    r = _validate(entry)
    assert not r.passed and "made-up.md" in r.reason


def test_datasource_not_in_known_datasources_fails():
    entry = _ok_entry(data_source="loki")
    r = _validate(entry)
    assert not r.passed and "loki" in r.reason


def test_derived_measurement_requires_source_metrics():
    entry = _ok_entry(measurement_used={"type": "derived_measurement", "name": "cpu_util_pct", "source_metrics": []})
    r = _validate(entry)
    assert not r.passed and "derived_measurement" in r.reason


def test_raw_metric_with_nonempty_source_metrics_fails():
    entry = _ok_entry(measurement_used={"type": "raw_metric", "name": "node_load1", "source_metrics": ["node_load5"]})
    r = _validate(entry)
    assert not r.passed and "raw_metric" in r.reason


def test_invalid_measurement_type_fails():
    entry = _ok_entry(measurement_used={"type": "guessed_metric", "name": "node_load1", "source_metrics": []})
    r = _validate(entry)
    assert not r.passed


# ---- Prometheus-specific: shape, fabricated metric, time grammar, Principle 9 ----


def test_prometheus_query_must_be_a_nonempty_string():
    entry = _ok_entry(query="")
    r = _validate(entry)
    assert not r.passed


def test_prometheus_query_must_be_a_string_not_a_dict():
    entry = _ok_entry(query={"not": "a promql string"})
    r = _validate(entry)
    assert not r.passed


def test_fabricated_metric_name_fails():
    entry = _ok_entry(
        measurement_used={"type": "raw_metric", "name": "node_totally_made_up", "source_metrics": []},
        query="node_totally_made_up",
    )
    r = _validate(entry)
    assert not r.passed and "not in any Metric Directory" in r.reason


def test_metric_name_must_actually_appear_in_query_string():
    entry = _ok_entry(query="node_load5")  # measurement_used.name is node_load1, query uses a different metric
    r = _validate(entry)
    assert not r.passed


def test_derived_measurement_all_source_metrics_must_be_known():
    entry = _ok_entry(
        measurement_used={"type": "derived_measurement", "name": "node_load1", "source_metrics": ["node_fabricated"]},
        query="node_load1 / node_fabricated",
    )
    r = _validate(entry)
    assert not r.passed and "node_fabricated" in r.reason


def test_time_range_missing_fails():
    entry = _ok_entry()
    del entry["time_range"]
    r = _validate(entry)
    assert not r.passed and "time_range" in r.reason


def test_time_range_bad_grammar_fails():
    entry = _ok_entry(time_range={"from": "yesterday", "to": "now", "step": "60s"})
    r = _validate(entry)
    assert not r.passed


def test_time_range_now_slash_d_suffix_is_accepted():
    """Regression test: an earlier draft of this validator used a regex that
    didn't accept the '/d' day-rounding suffix time_utils.py actually
    supports, which would have wrongly rejected a perfectly valid query."""
    entry = _ok_entry(time_range={"from": "now-1d/d", "to": "now/d", "step": "1h"})
    r = _validate(entry, labels_by_metric={"node_load1": []})
    assert r.passed, r.reason


def test_time_range_start_not_before_end_fails():
    entry = _ok_entry(time_range={"from": "now", "to": "now-1h", "step": "60s"})
    r = _validate(entry)
    assert not r.passed


def test_fixed_utc_time_in_prometheus_instant_and_range_contracts():
    instant = "2026-12-13T13:00:34Z"
    range_result = _validate(_ok_entry(query_type="range", time_range={
        "from": instant + "-5m", "to": instant, "step": "30s",
    }))
    instant_result = _validate(_ok_entry(query_type="instant", time_range={"time": instant}))
    assert range_result.passed, range_result.reason
    assert instant_result.passed, instant_result.reason


def test_step_resolving_to_zero_seconds_fails():
    entry = _ok_entry(time_range={"from": "now-1h", "to": "now", "step": "0s"})
    r = _validate(entry)
    assert not r.passed


def test_invented_label_key_fails_principle_9():
    entry = _ok_entry(query='node_load1{node_id="node-1"}')
    r = _validate(entry, labels_by_metric={"node_load1": ["instance", "job"]})
    assert not r.passed and "node_id" in r.reason and "Principle 9" in r.reason


def test_confirmed_label_key_passes():
    entry = _ok_entry(query='node_load1{instance="node-1:9100"}')
    r = _validate(entry, labels_by_metric={"node_load1": ["instance", "job"]})
    assert r.passed, r.reason


def test_label_key_in_aggregation_clause_is_checked_too():
    entry = _ok_entry(query="sum by (node_id) (node_load1)")
    r = _validate(entry, labels_by_metric={"node_load1": ["instance", "job"]})
    assert not r.passed and "node_id" in r.reason


def test_confirmed_aggregation_label_passes():
    entry = _ok_entry(query="sum by (instance) (node_load1)")
    r = _validate(entry, labels_by_metric={"node_load1": ["instance", "job"]})
    assert r.passed, r.reason


def test_label_discovery_failure_downgrades_to_warning_not_a_failure():
    """If discovery genuinely failed (None, not []) for every metric this
    query touches, the validator cannot tell a real label from an invented
    one -- it must warn, not reject, since rejecting would be a false
    positive caused by our own infrastructure, not the model's output."""
    entry = _ok_entry(query='node_load1{instance="node-1"}')
    r = _validate(entry, labels_by_metric={"node_load1": None})
    assert r.passed
    assert any("DISCOVERY FAILED".lower() not in w.lower() and "could not be confirmed" in w for w in r.warnings)


# ---- Prometheus-specific: Principle 9, VALUE half (the node-01/node-01:9200 bug) --


def test_incomplete_label_value_fails_principle_9():
    """Reproduces the real bug found in manual testing: the model generated
    `instance="node-01"` when the only live values are host:port pairs like
    `"node-01:9200"`. The label KEY ("instance") is real, so the existing
    key-only check passed this straight through with status "ok"; it then
    executed cleanly and returned an empty result. This must now fail
    closed instead, the same way an invented label KEY already does."""
    entry = _ok_entry(
        query='node_cpu_seconds_total{instance="node-01"}',
        measurement_used={"type": "raw_metric", "name": "node_cpu_seconds_total", "source_metrics": []},
    )
    r = _validate(
        entry,
        labels_by_metric={"node_cpu_seconds_total": ["instance"]},
        label_values_by_metric={"node_cpu_seconds_total": {
            "instance": ["node-00:9200", "node-01:9200", "node-02:9200", "node-03:9200"],
        }},
    )
    assert not r.passed
    assert "instance" in r.reason and "node-01" in r.reason and "Principle 9" in r.reason


def test_exact_confirmed_label_value_passes():
    entry = _ok_entry(
        query='node_cpu_seconds_total{instance="node-01:9200"}',
        measurement_used={"type": "raw_metric", "name": "node_cpu_seconds_total", "source_metrics": []},
    )
    r = _validate(
        entry,
        labels_by_metric={"node_cpu_seconds_total": ["instance"]},
        label_values_by_metric={"node_cpu_seconds_total": {
            "instance": ["node-00:9200", "node-01:9200", "node-02:9200", "node-03:9200"],
        }},
    )
    assert r.passed, r.reason


def test_label_value_check_is_skipped_without_confirmed_values():
    """No label_values_by_metric supplied at all (e.g. an older call site,
    or a metric for which value discovery wasn't available) -- must behave
    exactly like before this check existed, never a new false rejection."""
    entry = _ok_entry(
        query='node_cpu_seconds_total{instance="node-01"}',
        measurement_used={"type": "raw_metric", "name": "node_cpu_seconds_total", "source_metrics": []},
    )
    r = _validate(entry, labels_by_metric={"node_cpu_seconds_total": ["instance"]})
    assert r.passed, r.reason


def test_label_value_check_skipped_for_key_with_no_confirmed_values_entry():
    """A key that's confirmed to EXIST (Principle 9 key check passes) but
    has no entry in that metric's values dict -- e.g. its value set exceeded
    MAX_VALUES_PER_LABEL and was deliberately left unconfirmed -- must be
    fail-open, not treated as 'no valid values, reject everything.'"""
    entry = _ok_entry(
        query='node_cpu_seconds_total{cpu="17"}',
        measurement_used={"type": "raw_metric", "name": "node_cpu_seconds_total", "source_metrics": []},
    )
    r = _validate(
        entry,
        labels_by_metric={"node_cpu_seconds_total": ["cpu"]},
        label_values_by_metric={"node_cpu_seconds_total": {}},  # cpu present as a key but truncated -> not here
    )
    assert r.passed, r.reason


def test_incomplete_label_value_in_negation_does_not_fail():
    """`!=` excludes a value rather than asserting one -- excluding a value
    that doesn't exist is a harmless no-op, not a fabrication, so this is
    deliberately NOT checked the same way "=" is."""
    entry = _ok_entry(
        query='node_cpu_seconds_total{instance!="node-01"}',
        measurement_used={"type": "raw_metric", "name": "node_cpu_seconds_total", "source_metrics": []},
    )
    r = _validate(
        entry,
        labels_by_metric={"node_cpu_seconds_total": ["instance"]},
        label_values_by_metric={"node_cpu_seconds_total": {
            "instance": ["node-00:9200", "node-01:9200"],
        }},
    )
    assert r.passed, r.reason


def test_regex_label_selector_is_not_value_checked():
    """`=~` is a regex pattern, not a literal value -- checking it against a
    confirmed exact-value list would reject legitimate regex queries."""
    entry = _ok_entry(
        query='node_cpu_seconds_total{instance=~"node-0.*"}',
        measurement_used={"type": "raw_metric", "name": "node_cpu_seconds_total", "source_metrics": []},
    )
    r = _validate(
        entry,
        labels_by_metric={"node_cpu_seconds_total": ["instance"]},
        label_values_by_metric={"node_cpu_seconds_total": {
            "instance": ["node-00:9200", "node-01:9200"],
        }},
    )
    assert r.passed, r.reason


def test_label_value_extraction_excludes_dunder_name():
    entry = _ok_entry(
        query='{__name__="node_cpu_seconds_total", instance="node-00:9200"}',
        measurement_used={"type": "raw_metric", "name": "node_cpu_seconds_total", "source_metrics": []},
    )
    r = _validate(
        entry,
        labels_by_metric={"node_cpu_seconds_total": ["instance"]},
        label_values_by_metric={"node_cpu_seconds_total": {
            "instance": ["node-00:9200"],
        }},
    )
    assert r.passed, r.reason


def test_query_type_instant_uses_time_field_instead_of_range():
    entry = _ok_entry(query_type="instant", time_range={"time": "now"})
    r = _validate(entry, labels_by_metric={"node_load1": []})
    assert r.passed, r.reason


# ---- OpenSearch: structural-only (no domain reference exists yet) ---------------


def test_opensearch_entry_requires_dict_query():
    entry = _ok_entry(data_source="opensearch", query="not a dict", index="logs-*")
    r = validator.validate_contract(
        {"mode": "single", **entry}, known_datasources={"opensearch"}, known_references=KNOWN_REFS,
    )
    assert not r.passed


def test_opensearch_entry_requires_index():
    entry = _ok_entry(data_source="opensearch", query={"query": {"match_all": {}}})
    del entry["time_range"]
    r = validator.validate_contract(
        {"mode": "single", **entry}, known_datasources={"opensearch"}, known_references=KNOWN_REFS,
    )
    assert not r.passed and "index" in r.reason


def test_valid_opensearch_entry_passes_with_a_warning():
    entry = _ok_entry(data_source="opensearch", query={"query": {"match_all": {}}}, index="logs-*")
    del entry["time_range"]
    r = validator.validate_contract(
        {"mode": "single", **entry}, known_datasources={"opensearch"}, known_references=KNOWN_REFS,
    )
    assert r.passed
    assert r.warnings  # flagged as structural-only, not silently treated as fully confirmed


# ---- other statuses ---------------------------------------------------------------


def test_ambiguous_metric_requires_two_or_more_candidates():
    entry = {"status": "ambiguous_metric", "reference_used": REF, "clarification": "which one?",
             "explanation": "x", "candidates": [{"name": "a", "purpose": "p"}]}
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS)
    assert not r.passed


def test_ambiguous_metric_with_two_candidates_passes():
    entry = {"status": "ambiguous_metric", "reference_used": REF, "clarification": "which one?",
             "explanation": "x",
             "candidates": [{"name": "a", "purpose": "p"}, {"name": "b", "purpose": "q"}]}
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS)
    assert r.passed, r.reason


def test_declined_requires_valid_reason_enum():
    entry = {"status": "declined", "reason": "i_dont_like_it", "explanation": "x"}
    r = validator.validate_contract({"mode": "single", **entry})
    assert not r.passed


def test_declined_parameter_requires_clarification_needs_clarification_field():
    entry = {"status": "declined", "reason": "parameter_requires_clarification", "explanation": "x"}
    r = validator.validate_contract({"mode": "single", **entry})
    assert not r.passed and "clarification" in r.reason


def test_declined_nonsensical_input_passes_without_clarification():
    entry = {"status": "declined", "reason": "nonsensical_input", "explanation": "x"}
    r = validator.validate_contract({"mode": "single", **entry})
    assert r.passed, r.reason


def test_unsupported_metric_requires_fields():
    entry = {"status": "unsupported_metric", "reference_used": REF, "explanation": "x"}
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS)
    assert not r.passed  # missing requested_measurement


def test_unmapped_requires_explanation():
    r = validator.validate_contract({"mode": "single", "status": "unmapped"})
    assert not r.passed


def test_out_of_scope_action_requires_fields():
    r = validator.validate_contract({"mode": "single", "status": "out_of_scope_action", "explanation": "x"})
    assert not r.passed  # missing requested_action


# ---- alert_rule_proposed (SKILL.md Section 12) -------------------------------------


def _alert_entry(**overrides):
    entry = {
        "status": "alert_rule_proposed",
        "reference_used": REF,
        "measurement_used": {"type": "raw_metric", "name": "node_cpu_seconds_total", "source_metrics": []},
        "data_source": "prometheus",
        "alert_rule": {
            "title": "High CPU utilization",
            "condition_query": '100 - (avg(rate(node_cpu_seconds_total{mode="idle"}[1m])) * 100)',
            "comparison": {"operator": ">", "threshold": 90},
            "for_duration": "5m",
            "folder": "alerts-folder",
            "datasource_uid": None,
        },
        "explanation": "Derived from the verified idle-based CPU utilization expression. Proposal only.",
    }
    entry.update(overrides)
    return entry


def test_valid_alert_rule_proposed_passes():
    r = validator.validate_contract({"mode": "single", **_alert_entry()},
                                     known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert r.passed, r.reason


def test_alert_rule_proposed_missing_alert_rule_object_fails():
    entry = _alert_entry()
    del entry["alert_rule"]
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert not r.passed and "alert_rule" in r.reason


def test_alert_rule_proposed_reference_not_known_fails():
    entry = _alert_entry(reference_used="references/node-exporter/made-up.md")
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert not r.passed and "made-up.md" in r.reason


def test_alert_rule_proposed_non_prometheus_datasource_fails():
    entry = _alert_entry(data_source="opensearch")
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS,
                                     known_datasources={"opensearch"})
    assert not r.passed and "prometheus" in r.reason


def test_alert_rule_proposed_condition_query_must_reference_the_resolved_metric():
    """Section 12.4's core non-fabrication check: a condition_query that
    doesn't even mention the resolved metric can't have been derived from
    that metric's verified base expression."""
    entry = _alert_entry(alert_rule={
        **_alert_entry()["alert_rule"], "condition_query": "some_other_metric_entirely > 90",
    })
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert not r.passed and "node_cpu_seconds_total" in r.reason


def test_alert_rule_proposed_missing_comparison_fails():
    alert_rule = {k: v for k, v in _alert_entry()["alert_rule"].items() if k != "comparison"}
    entry = _alert_entry(alert_rule=alert_rule)
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert not r.passed and "comparison" in r.reason


def test_alert_rule_proposed_invalid_comparison_operator_fails():
    alert_rule = {**_alert_entry()["alert_rule"], "comparison": {"operator": "roughly", "threshold": 90}}
    entry = _alert_entry(alert_rule=alert_rule)
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert not r.passed and "operator" in r.reason


def test_alert_rule_proposed_non_numeric_threshold_fails():
    """Never invent a threshold -- and never silently coerce a
    non-numeric one either."""
    alert_rule = {**_alert_entry()["alert_rule"], "comparison": {"operator": ">", "threshold": "high"}}
    entry = _alert_entry(alert_rule=alert_rule)
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert not r.passed and "threshold" in r.reason


def test_alert_rule_proposed_numeric_string_threshold_is_coerced():
    """Defensive coercion: a threshold that came through as '90' or '90%'
    (the LLM ignoring 'JSON number, not string') carries the same
    user-supplied information as 90 -- the non-fabrication rule is about
    not INVENTING a threshold, not about JSON typing. Must accept."""
    for raw in ["90", "90.5", "90%", "  85 ", "72°"]:
        alert_rule = {**_alert_entry()["alert_rule"], "comparison": {"operator": ">", "threshold": raw}}
        entry = _alert_entry(alert_rule=alert_rule)
        r = validator.validate_contract({"mode": "single", **entry},
                                         known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
        assert r.passed, f"expected {raw!r} to coerce, got: {r.reason}"


def test_alert_rule_proposed_missing_threshold_fails():
    alert_rule = {**_alert_entry()["alert_rule"], "comparison": {"operator": ">"}}
    entry = _alert_entry(alert_rule=alert_rule)
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert not r.passed and "threshold" in r.reason


def test_alert_rule_proposed_missing_for_duration_fails():
    alert_rule = {k: v for k, v in _alert_entry()["alert_rule"].items() if k != "for_duration"}
    entry = _alert_entry(alert_rule=alert_rule)
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert not r.passed and "for_duration" in r.reason


def test_alert_rule_proposed_missing_folder_fails():
    """Section 12.5: folder must have already been supplied by the
    surrounding application (pipeline.py's _apply_alert_rule_defaults) by
    the time this reaches validation -- an empty folder here means that
    deterministic step was skipped or deployment config is missing."""
    alert_rule = {**_alert_entry()["alert_rule"], "folder": None}
    entry = _alert_entry(alert_rule=alert_rule)
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert not r.passed and "folder" in r.reason


def test_alert_rule_proposed_nonnull_datasource_uid_fails():
    """Section 12.5: datasource_uid must be null at this stage -- it's the
    surrounding application's job to resolve it, only at confirmation time,
    never the Generator's."""
    alert_rule = {**_alert_entry()["alert_rule"], "datasource_uid": "should-not-be-set-yet"}
    entry = _alert_entry(alert_rule=alert_rule)
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert not r.passed and "datasource_uid" in r.reason


def test_alert_rule_proposed_missing_title_fails():
    alert_rule = {k: v for k, v in _alert_entry()["alert_rule"].items() if k != "title"}
    entry = _alert_entry(alert_rule=alert_rule)
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert not r.passed and "title" in r.reason


# ---- alert_rule_proposed: Principle 9 now also applies to condition_query ----------
#
# Closes a real, pre-existing gap: SKILL.md Section 12.4 has always stated
# condition_query is built via "the EXACT SAME procedure Step 5 already
# uses" for an ordinary read query, but _validate_alert_rule_proposed never
# actually checked it for invented label keys or unconfirmed label values
# the way _validate_prometheus_entry has always checked a read query. These
# mirror that file's Principle-9 tests, applied to the alert path instead.


def test_alert_condition_query_with_invented_label_key_fails_principle_9():
    entry = _alert_entry(alert_rule={
        **_alert_entry()["alert_rule"],
        "condition_query": '100 - (avg(rate(node_cpu_seconds_total{made_up_key="x", mode="idle"}[1m])) * 100)',
    })
    r = validator.validate_contract(
        {"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
        labels_by_metric={"node_cpu_seconds_total": ["mode", "instance"]},
    )
    assert not r.passed and "made_up_key" in r.reason and "Principle 9" in r.reason


def test_alert_condition_query_with_confirmed_label_key_passes():
    entry = _alert_entry(alert_rule={
        **_alert_entry()["alert_rule"],
        "condition_query": '100 - (avg(rate(node_cpu_seconds_total{mode="idle"}[1m])) * 100)',
    })
    r = validator.validate_contract(
        {"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
        labels_by_metric={"node_cpu_seconds_total": ["mode", "instance"]},
    )
    assert r.passed, r.reason


def test_alert_condition_query_with_incomplete_label_value_fails_principle_9():
    """The same node-01/node-01:9200 bug, reproduced on the alert-creation
    path specifically -- this is the gap the docstring above describes as
    arguably worse than the read-query version, since a proposed alert can
    be confirmed and left running."""
    entry = _alert_entry(alert_rule={
        **_alert_entry()["alert_rule"],
        "condition_query": '100 - (avg(rate(node_cpu_seconds_total{instance="node-01", mode="idle"}[1m])) * 100)',
    })
    r = validator.validate_contract(
        {"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
        labels_by_metric={"node_cpu_seconds_total": ["mode", "instance"]},
        label_values_by_metric={"node_cpu_seconds_total": {
            "instance": ["node-00:9200", "node-01:9200"],
        }},
    )
    assert not r.passed and "instance" in r.reason and "node-01" in r.reason and "Principle 9" in r.reason


def test_alert_condition_query_with_exact_confirmed_label_value_passes():
    entry = _alert_entry(alert_rule={
        **_alert_entry()["alert_rule"],
        "condition_query": '100 - (avg(rate(node_cpu_seconds_total{instance="node-01:9200", mode="idle"}[1m])) * 100)',
    })
    r = validator.validate_contract(
        {"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
        labels_by_metric={"node_cpu_seconds_total": ["mode", "instance"]},
        label_values_by_metric={"node_cpu_seconds_total": {
            "instance": ["node-00:9200", "node-01:9200"],
        }},
    )
    assert r.passed, r.reason


def test_alert_condition_query_label_checks_are_skipped_without_discovery_data():
    """Backward compatibility: existing call sites/tests that validate an
    alert entry without labels_by_metric/label_values_by_metric at all must
    behave exactly as before this fix -- never a new false rejection."""
    entry = _alert_entry(alert_rule={
        **_alert_entry()["alert_rule"],
        "condition_query": '100 - (avg(rate(node_cpu_seconds_total{instance="node-01", mode="idle"}[1m])) * 100)',
    })
    r = validator.validate_contract({"mode": "single", **entry}, known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert r.passed, r.reason


def test_alert_rule_proposed_is_always_single_mode_in_the_documented_set():
    """Documents the Section 12.5 invariant even though nothing in this
    codebase currently enforces it structurally -- see validator.py's
    _ALWAYS_SINGLE_STATUSES."""
    assert "alert_rule_proposed" in validator._ALWAYS_SINGLE_STATUSES


def test_alert_rule_proposed_is_a_valid_top_level_status():
    assert "alert_rule_proposed" in validator._VALID_STATUSES


# ---- Phase 12/13 (Batch 4): catalog status integration -----------------------------
#
# CATALOG_STATUS_BY_METRIC below deliberately covers all four CatalogStatus
# values, so tests can flip a single metric's status without constructing a
# real Catalog object -- validator.py only ever consumes the small
# {name: status_string} mapping app/pipeline.py's _catalog_status_by_metric
# builds, never a Catalog itself.

CATALOG_STATUS_BY_METRIC = {
    "node_load1": "approved",
    "node_cpu_seconds_total": "approved",
    "node_memory_MemFree_bytes": "approved_unavailable",
    "node_filesystem_free_bytes": "discovered_pending_review",
    "node_disk_io_now": "rejected",
}


def _validate_with_catalog_status(entry, catalog_status_by_metric=None, known_metrics=None):
    contract = {"mode": "single", **entry}
    return validator.validate_contract(
        contract,
        known_metrics=KNOWN_METRICS if known_metrics is None else known_metrics,
        known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
        catalog_status_by_metric=catalog_status_by_metric,
    )


# -- Phase 12: ordinary query path ---------------------------------------------------


def test_known_valid_metric_remains_valid_with_catalog_status_supplied():
    """Requirement #4/#5: a known metric with catalog status 'approved'
    passes exactly as it did before Phase 12."""
    r = _validate_with_catalog_status(_ok_entry(), catalog_status_by_metric=CATALOG_STATUS_BY_METRIC)
    assert r.passed, r.reason


def test_unknown_fabricated_metric_remains_rejected_by_known_metrics_first():
    """Requirement #4: known_metrics is still the FIRST gate -- a fabricated
    metric name is rejected on that basis before catalog status is ever
    consulted, regardless of what catalog_status_by_metric contains."""
    entry = _ok_entry(
        measurement_used={"type": "raw_metric", "name": "totally_made_up_metric", "source_metrics": []},
        query="totally_made_up_metric",
    )
    r = _validate_with_catalog_status(entry, catalog_status_by_metric=CATALOG_STATUS_BY_METRIC)
    assert not r.passed and "fabricated" in r.reason


def test_approved_unavailable_catalog_metric_is_consistent_with_intended_semantics():
    """Requirement #6: 'approved_unavailable' is NOT one of the disallowed
    statuses (only discovered_pending_review/rejected are) -- a metric with
    this status, if it's also in known_metrics, must remain valid. This
    mirrors search.py's own DEFAULT_STATUSES allow-list (approved +
    approved_unavailable), which validator.py deliberately does not
    second-guess."""
    known = KNOWN_METRICS | {"node_memory_MemFree_bytes"}
    entry = _ok_entry(
        measurement_used={"type": "raw_metric", "name": "node_memory_MemFree_bytes", "source_metrics": []},
        query="node_memory_MemFree_bytes",
    )
    r = _validate_with_catalog_status(entry, catalog_status_by_metric=CATALOG_STATUS_BY_METRIC, known_metrics=known)
    assert r.passed, r.reason


def test_discovered_pending_review_metric_does_not_become_normally_valid():
    """Requirement #7: even if a discovered_pending_review metric somehow
    also ended up in known_metrics, catalog status must still reject it --
    this is the core Phase 12 guarantee."""
    known = KNOWN_METRICS | {"node_filesystem_free_bytes"}
    entry = _ok_entry(
        measurement_used={"type": "raw_metric", "name": "node_filesystem_free_bytes", "source_metrics": []},
        query="node_filesystem_free_bytes",
    )
    r = _validate_with_catalog_status(entry, catalog_status_by_metric=CATALOG_STATUS_BY_METRIC, known_metrics=known)
    assert not r.passed and "discovered_pending_review" in r.reason


def test_rejected_metric_does_not_become_normally_valid():
    """Requirement #8: same guarantee for 'rejected'."""
    known = KNOWN_METRICS | {"node_disk_io_now"}
    entry = _ok_entry(
        measurement_used={"type": "raw_metric", "name": "node_disk_io_now", "source_metrics": []},
        query="node_disk_io_now",
    )
    r = _validate_with_catalog_status(entry, catalog_status_by_metric=CATALOG_STATUS_BY_METRIC, known_metrics=known)
    assert not r.passed and "rejected" in r.reason


def test_catalog_unavailable_does_not_weaken_known_metrics_validation():
    """Requirement #9: catalog_status_by_metric=None (flag off, or catalog
    failed to load) must not change known_metrics' own behavior at all --
    a fabricated metric is still rejected, a known-good metric still
    passes."""
    good = _validate_with_catalog_status(_ok_entry(), catalog_status_by_metric=None)
    assert good.passed, good.reason

    bad_entry = _ok_entry(
        measurement_used={"type": "raw_metric", "name": "totally_made_up_metric", "source_metrics": []},
        query="totally_made_up_metric",
    )
    bad = _validate_with_catalog_status(bad_entry, catalog_status_by_metric=None)
    assert not bad.passed and "fabricated" in bad.reason


def test_catalog_unavailable_does_not_cause_a_false_rejection():
    """Requirement #9 (converse direction): an empty catalog_status_by_metric
    must never be treated as 'reject everything' -- a legitimately known
    metric with no catalog-status entry at all still passes."""
    r = _validate_with_catalog_status(_ok_entry(), catalog_status_by_metric={})
    assert r.passed, r.reason


def test_existing_validator_behavior_remains_intact_without_catalog_status_kwarg():
    """Requirement #10: calling validate_contract exactly as every
    pre-Phase-12 caller did (no catalog_status_by_metric kwarg at all)
    behaves identically to before this phase existed."""
    r = _validate(_ok_entry(), labels_by_metric={"node_load1": ["instance", "job"]})
    assert r.passed, r.reason


def test_check_catalog_status_helper_is_a_noop_for_metric_with_no_catalog_entry():
    """A metric present in known_metrics but simply absent from
    catalog_status_by_metric (e.g. it predates the catalog, or belongs to a
    domain the catalog has no opinion about) must pass -- absence is not
    itself a disallowed status."""
    r = validator._check_catalog_status(["node_load1"], {"some_other_metric": "rejected"})
    assert r.passed, r.reason


# -- Phase 13: alert-rule proposal path -----------------------------------------------


def test_valid_alert_metric_passes_with_known_metrics_and_catalog_status():
    """Requirement #11."""
    entry = _alert_entry()  # measurement_used.name == "node_cpu_seconds_total"
    r = validator.validate_contract(
        {"mode": "single", **entry},
        known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
        known_metrics=KNOWN_METRICS, catalog_status_by_metric=CATALOG_STATUS_BY_METRIC,
    )
    assert r.passed, r.reason


def test_unknown_alert_metric_is_rejected():
    """Requirement #12: this is the Phase 13 gap fix itself -- previously
    _validate_alert_rule_proposed never checked known_metrics at all."""
    entry = _alert_entry(measurement_used={"type": "raw_metric", "name": "made_up_alert_metric",
                                            "source_metrics": []})
    entry["alert_rule"] = {**entry["alert_rule"], "condition_query": "made_up_alert_metric > 90"}
    r = validator.validate_contract(
        {"mode": "single", **entry},
        known_references=KNOWN_REFS, known_datasources=KNOWN_DS, known_metrics=KNOWN_METRICS,
    )
    assert not r.passed and "fabricated" in r.reason


def test_discovered_pending_review_alert_metric_is_rejected():
    """Requirement #13."""
    known = KNOWN_METRICS | {"node_filesystem_free_bytes"}
    entry = _alert_entry(measurement_used={"type": "raw_metric", "name": "node_filesystem_free_bytes",
                                            "source_metrics": []})
    entry["alert_rule"] = {**entry["alert_rule"], "condition_query": "node_filesystem_free_bytes < 10"}
    r = validator.validate_contract(
        {"mode": "single", **entry},
        known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
        known_metrics=known, catalog_status_by_metric=CATALOG_STATUS_BY_METRIC,
    )
    assert not r.passed and "discovered_pending_review" in r.reason


def test_rejected_alert_metric_is_rejected():
    """Requirement #14."""
    known = KNOWN_METRICS | {"node_disk_io_now"}
    entry = _alert_entry(measurement_used={"type": "raw_metric", "name": "node_disk_io_now",
                                            "source_metrics": []})
    entry["alert_rule"] = {**entry["alert_rule"], "condition_query": "node_disk_io_now > 1000"}
    r = validator.validate_contract(
        {"mode": "single", **entry},
        known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
        known_metrics=known, catalog_status_by_metric=CATALOG_STATUS_BY_METRIC,
    )
    assert not r.passed and "rejected" in r.reason


def test_existing_alert_validation_rules_still_work_without_known_metrics_or_catalog_status():
    """Requirement #15: every existing alert test in this file (above)
    calls validate_contract without known_metrics/catalog_status_by_metric
    at all -- confirm that convention still yields a pass for a
    structurally-valid proposal, i.e. the new checks are additive-only."""
    r = validator.validate_contract({"mode": "single", **_alert_entry()},
                                     known_references=KNOWN_REFS, known_datasources=KNOWN_DS)
    assert r.passed, r.reason


def test_alert_and_query_paths_agree_on_rejected_status_for_the_same_metric():
    """Requirement: the two paths must not disagree about whether a
    pending/rejected metric is allowed (both call the same
    _check_catalog_status helper)."""
    known = KNOWN_METRICS | {"node_disk_io_now"}

    query_entry = _ok_entry(
        measurement_used={"type": "raw_metric", "name": "node_disk_io_now", "source_metrics": []},
        query="node_disk_io_now",
    )
    query_result = _validate_with_catalog_status(query_entry, catalog_status_by_metric=CATALOG_STATUS_BY_METRIC,
                                                  known_metrics=known)

    alert_entry = _alert_entry(measurement_used={"type": "raw_metric", "name": "node_disk_io_now",
                                                  "source_metrics": []})
    alert_entry["alert_rule"] = {**alert_entry["alert_rule"], "condition_query": "node_disk_io_now > 1000"}
    alert_result = validator.validate_contract(
        {"mode": "single", **alert_entry},
        known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
        known_metrics=known, catalog_status_by_metric=CATALOG_STATUS_BY_METRIC,
    )

    assert not query_result.passed and not alert_result.passed
    assert "rejected" in query_result.reason and "rejected" in alert_result.reason


def test_multi_metric_derived_measurement_checks_every_source_metric_against_catalog_status():
    """Multi-metric coverage: a derived_measurement's source_metrics are
    checked individually, same as known_metrics already does -- a single
    rejected source metric is enough to fail the whole entry, even if the
    measurement's own top-level name is fine."""
    known = KNOWN_METRICS | {"node_disk_io_now", "node_load5"}
    entry = _ok_entry(
        measurement_used={"type": "derived_measurement", "name": "node_load5",
                           "source_metrics": ["node_disk_io_now"]},
        query="node_load5 / node_disk_io_now",
    )
    r = _validate_with_catalog_status(entry, catalog_status_by_metric=CATALOG_STATUS_BY_METRIC, known_metrics=known)
    assert not r.passed and "node_disk_io_now" in r.reason and "rejected" in r.reason

# -- Batch 2 (Phase 3): candidate-scope enforcement ----------------------------------


def _validate_with_scope(entry, candidate_metric_scope=None, known_metrics=None):
    return validator.validate_contract(
        {"mode": "single", **entry},
        known_metrics=KNOWN_METRICS if known_metrics is None else known_metrics,
        known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
        candidate_metric_scope=candidate_metric_scope,
    )


def test_candidate_in_scope_passes():
    """A metric that's both known AND inside the current candidate scope
    validates exactly as it always did."""
    r = _validate_with_scope(_ok_entry(), candidate_metric_scope={"node_load1", "node_cpu_seconds_total"})
    assert r.passed, r.reason


def test_known_metric_outside_candidate_scope_is_rejected():
    """The core Phase 3 guarantee: node_load1 is a perfectly real,
    known_metrics-valid metric, but if the current attempt's candidate
    scope is {node_cpu_seconds_total} only, node_load1 must be rejected
    -- and flagged as a candidate_scope_violation specifically (so
    pipeline.py knows this is Level-2-retryable, unlike a fabricated
    metric)."""
    r = _validate_with_scope(_ok_entry(), candidate_metric_scope={"node_cpu_seconds_total"})
    assert not r.passed
    assert r.candidate_scope_violation
    assert "node_load1" in r.reason and "candidate scope" in r.reason


def test_fabricated_metric_outside_scope_is_rejected_by_known_metrics_first_not_scope():
    """Ordering requirement: known_metrics is checked BEFORE candidate
    scope, so a fabricated metric is rejected as fabricated (not flagged
    as a retryable candidate_scope_violation) even if it's also, by
    coincidence, absent from the candidate scope."""
    entry = _ok_entry(
        measurement_used={"type": "raw_metric", "name": "totally_made_up_metric", "source_metrics": []},
        query="totally_made_up_metric",
    )
    r = _validate_with_scope(entry, candidate_metric_scope={"node_cpu_seconds_total"})
    assert not r.passed
    assert not r.candidate_scope_violation
    assert "fabricated" in r.reason


def test_empty_candidate_scope_is_a_noop_like_catalog_status():
    """None/empty candidate_metric_scope means no additional restriction
    beyond known_metrics -- exactly what a Level-2 attempt, a
    flag-off deployment, or a Level-1 miss all look like."""
    assert _validate_with_scope(_ok_entry(), candidate_metric_scope=None).passed
    assert _validate_with_scope(_ok_entry(), candidate_metric_scope=set()).passed


def test_candidate_scope_and_catalog_status_are_independent_checks():
    """A metric can be IN the candidate scope but still rejected by
    catalog status (pending/rejected) -- the two checks don't shadow each
    other. Uses candidate_metric_scope alongside catalog_status_by_metric
    directly via validate_contract."""
    known = KNOWN_METRICS | {"node_filesystem_free_bytes"}
    entry = _ok_entry(
        measurement_used={"type": "raw_metric", "name": "node_filesystem_free_bytes", "source_metrics": []},
        query="node_filesystem_free_bytes",
    )
    r = validator.validate_contract(
        {"mode": "single", **entry},
        known_metrics=known, known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
        candidate_metric_scope={"node_filesystem_free_bytes"},
        catalog_status_by_metric=CATALOG_STATUS_BY_METRIC,
    )
    assert not r.passed
    assert not r.candidate_scope_violation  # rejected by catalog status, not scope
    assert "discovered_pending_review" in r.reason


def test_multi_metric_scope_enforcement_checks_every_result_not_just_the_first():
    """Multi-mode: the first result is in scope, the second is not -- the
    whole contract must fail, flagged as a candidate_scope_violation,
    with the violating result's index in the reason."""
    in_scope = _ok_entry(measurement_used={"type": "raw_metric", "name": "node_cpu_seconds_total", "source_metrics": []},
                          query="node_cpu_seconds_total")
    out_of_scope = _ok_entry()  # node_load1
    r = validator.validate_contract(
        {"mode": "multi", "results": [in_scope, out_of_scope], "synthesis": None},
        known_metrics=KNOWN_METRICS, known_references=KNOWN_REFS, known_datasources=KNOWN_DS,
        candidate_metric_scope={"node_cpu_seconds_total"},
    )
    assert not r.passed
    assert r.candidate_scope_violation
    assert "results[1]" in r.reason and "node_load1" in r.reason


def test_derived_measurement_source_metric_outside_scope_is_rejected():
    """Multi-metric within ONE entry: a derived_measurement's source_metrics
    are checked against the candidate scope individually, same as
    known_metrics/catalog-status already do."""
    known = KNOWN_METRICS | {"node_load5"}
    entry = _ok_entry(
        measurement_used={"type": "derived_measurement", "name": "node_load5",
                           "source_metrics": ["node_cpu_seconds_total"]},
        query="node_load5 / node_cpu_seconds_total",
    )
    r = _validate_with_scope(entry, candidate_metric_scope={"node_load5"}, known_metrics=known)
    assert not r.passed
    assert r.candidate_scope_violation
    assert "node_cpu_seconds_total" in r.reason


# -- Batch 2 (Phase 3): candidate-scope enforcement, alert-rule path -----------------


def test_alert_metric_in_candidate_scope_passes():
    entry = _alert_entry()  # measurement_used.name == "node_cpu_seconds_total"
    r = validator.validate_contract(
        {"mode": "single", **entry},
        known_references=KNOWN_REFS, known_datasources=KNOWN_DS, known_metrics=KNOWN_METRICS,
        candidate_metric_scope={"node_cpu_seconds_total"},
    )
    assert r.passed, r.reason


def test_alert_metric_outside_candidate_scope_is_rejected():
    entry = _alert_entry()  # measurement_used.name == "node_cpu_seconds_total"
    r = validator.validate_contract(
        {"mode": "single", **entry},
        known_references=KNOWN_REFS, known_datasources=KNOWN_DS, known_metrics=KNOWN_METRICS,
        candidate_metric_scope={"node_load1"},
    )
    assert not r.passed
    assert r.candidate_scope_violation


def test_check_candidate_scope_helper_directly():
    assert validator._check_candidate_scope(["node_load1"], None).passed
    assert validator._check_candidate_scope(["node_load1"], set()).passed
    assert validator._check_candidate_scope(["node_load1"], {"node_load1"}).passed
    r = validator._check_candidate_scope(["node_load1"], {"node_cpu_seconds_total"})
    assert not r.passed and r.candidate_scope_violation
