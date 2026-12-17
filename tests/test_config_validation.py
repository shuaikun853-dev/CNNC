# -*- coding: utf-8 -*-
"""WP9 config-governance regressions (RED-first).

Covers the silent-degradation gaps:
1. same-product policy config missing -> explicit degraded mode with source,
   effective value and a WARNING (never a bare LEGACY_POLICY fallback).
2. present-but-invalid policy config -> loud error that names the config path.
3. malformed data/model.env lines -> surfaced line-by-line (never silently
   skipped, never print secret values).
4. category-control degradation -> explicit WARNING, not just a warning string.
5. work_01 model concurrency clamp -> logs the effective value; invalid
   configured value fails loudly instead of silently falling back.

The effective production values in config/same_product_match.json are not
changed by these tests; they only exercise the loaders.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from app.services import same_product_match_policy as policy_module
from app.services.same_product_match_policy import (
    SameProductPolicyError,
    load_same_product_policy,
)
from app.services import category_control as category_control_module


CONFIG_REL = Path("config") / "same_product_match.json"


def _valid_policy_document(**overrides):
    document = {
        "schema_version": 1,
        "enabled": True,
        "policy_version": "attributes_binary_v1",
        "effective_business_date": "2026-11-24",
        "request_timeout_seconds": 180,
        "max_concurrency": 12,
        "batch_size": 1,
        "max_attempts": 3,
        "max_elapsed_seconds": 300,
        "highlight_not_same": True,
        "not_same_fill_color": "FFEB9C",
        "highlight_scope": "cell",
    }
    document.update(overrides)
    return document


# ---- 1+2: same-product policy loader diagnostics ------------------------------


def test_missing_same_product_config_is_explicit_degraded_mode(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=policy_module.__name__)
    policy = load_same_product_policy(tmp_path, "2026-12-10")

    # Explicit degraded mode, not a silent LEGACY_POLICY identity swap.
    assert policy.degraded is True
    assert policy.degraded_reason
    assert "missing" in policy.degraded_reason.lower()
    assert policy.config_source.endswith(str(CONFIG_REL).replace("/", "_")) or (
        "same_product_match.json" in policy.config_source
    )
    assert policy.is_legacy
    summary = policy.effective_summary()
    assert summary["degraded"] is True
    assert summary["policy_version"] == "legacy"
    assert summary["config_source"] == policy.config_source
    assert any("same-product policy config" in rec.message.lower() for rec in caplog.records)


def test_valid_same_product_config_records_source_and_effective_values(tmp_path):
    path = tmp_path / CONFIG_REL
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_valid_policy_document()), encoding="utf-8")

    policy = load_same_product_policy(tmp_path, "2026-12-10")

    assert policy.degraded is False
    assert policy.degraded_reason == ""
    assert policy.config_source == str(path)
    assert policy.config_sha256
    summary = policy.effective_summary()
    assert summary["config_sha256"] == policy.config_sha256
    assert summary["max_concurrency"] == 12
    assert summary["batch_size"] == 1
    assert summary["selected"] is True
    assert summary["config_source"] == str(path)


def test_invalid_policy_config_error_names_the_source_path(tmp_path):
    path = tmp_path / CONFIG_REL
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(SameProductPolicyError) as caught:
        load_same_product_policy(tmp_path, "2026-12-10")
    assert str(path) in str(caught.value)


def test_invalid_policy_field_error_names_the_source_path(tmp_path):
    path = tmp_path / CONFIG_REL
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(_valid_policy_document(max_concurrency="not-an-int")),
        encoding="utf-8",
    )

    with pytest.raises(SameProductPolicyError) as caught:
        load_same_product_policy(tmp_path, "2026-12-10")
    assert str(path) in str(caught.value)


# ---- 3: malformed data/model.env lines must be surfaced ----------------------


def test_malformed_model_env_line_is_surfaced_without_leaking_value(tmp_path, capsys):
    from app.services import incremental_audit_runtime as runtime_module

    env = tmp_path / "model.env"
    env.write_text(
        "# comment is fine\n"
        "TITLE_MATCH_MODEL_API_KEY=super-secret-value\n"
        "THIS LINE HAS NO EQUALS SIGN\n"
        "\n"
        "EMPTY_VALUE_KEY=\n",
        encoding="utf-8",
    )

    parsed = runtime_module._parse_env_file(env)

    assert parsed["TITLE_MATCH_MODEL_API_KEY"] == "super-secret-value"
    err = capsys.readouterr().err
    assert "model.env" in err
    assert "malformed" in err.lower()
    assert "super-secret-value" not in err
    # line numbers are surfaced for both bad shapes
    assert ":3" in err or "line 3" in err.lower()
    assert ":5" in err or "line 5" in err.lower()


def test_model_env_clean_file_emits_no_warning(tmp_path, capsys):
    from app.services import incremental_audit_runtime as runtime_module

    env = tmp_path / "model.env"
    env.write_text(
        "# comment\nTITLE_MATCH_MODEL_NAME=model-x\n",
        encoding="utf-8",
    )
    assert runtime_module._parse_env_file(env) == {"TITLE_MATCH_MODEL_NAME": "model-x"}
    assert capsys.readouterr().err == ""


# ---- 4: category-control degradation must be logged -------------------------


def test_category_control_missing_config_is_logged(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=category_control_module.__name__)
    path = tmp_path / "category_control.json"
    control = category_control_module.load_category_control(path)

    # Missing config keeps the historical "disabled" decision, but it is an
    # explicit logged default now, never a silent one.
    assert control.index is None
    assert any(
        "category-control config missing" in rec.message and str(path) in rec.message
        for rec in caplog.records
    )


def test_category_control_broken_config_is_logged_with_warning(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=category_control_module.__name__)
    path = tmp_path / "category_control.json"
    path.write_text("{broken", encoding="utf-8")

    control = category_control_module.load_category_control(path)

    assert control.warning
    assert any("degraded" in rec.message.lower() for rec in caplog.records)


# ---- 5: work_01 clamp logging + invalid fails loudly ------------------------


def test_work01_concurrency_clamp_logs_effective_value(monkeypatch, caplog):
    from app.workflows import work_01_saas_approval_json_audit as work01

    monkeypatch.setenv("TITLE_MATCH_MODEL_CONCURRENCY", "99")
    caplog.set_level(logging.WARNING, logger=work01.__name__)

    assert work01._title_model_concurrency() == 4
    assert any(
        "TITLE_MATCH_MODEL_CONCURRENCY" in rec.message and "4" in rec.message
        for rec in caplog.records
    )


def test_work01_invalid_concurrency_fails_loudly(monkeypatch):
    from app.workflows import work_01_saas_approval_json_audit as work01

    monkeypatch.setenv("TITLE_MATCH_MODEL_CONCURRENCY", "not-a-number")
    with pytest.raises(ValueError) as caught:
        work01._title_model_concurrency()
    assert "TITLE_MATCH_MODEL_CONCURRENCY" in str(caught.value)


def test_work01_invalid_batch_concurrency_fails_loudly(monkeypatch):
    from app.workflows import work_01_saas_approval_json_audit as work01

    monkeypatch.setenv("TITLE_MATCH_MODEL_BATCH_CONCURRENCY", "not-a-number")
    with pytest.raises(ValueError) as caught:
        work01._title_model_batch_concurrency()
    assert "TITLE_MATCH_MODEL_BATCH_CONCURRENCY" in str(caught.value)
