import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import nbformat
import pytest
from nbclient import NotebookClient

from scripts.execute_notebook_fixture import NOTEBOOK_CASES, workspace_exercise

ROOT = Path(__file__).resolve().parents[1]


def test_examples_import_without_credentials_or_requests():
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in ("MORPHIQ_API_BASE_URL", "MORPHIQ_API_KEY")
    }
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import examples.account, examples.rate_card_quote, examples.list_models, "
            "examples.price_european, examples.price_american, "
            "examples.price_async, examples.quickstart, "
            "examples.identify_regime, examples.identify_regime_async, "
            "examples.greeks, examples.greeks_async, examples.standard_greeks, "
            "examples.implied_volatility, examples.implied_volatility_async, "
            "examples.implied_greeks, examples.implied_greeks_async, "
            "examples.batch_price, examples.batch_price_async, "
            "examples.chunked_price, examples.chunked_price_async, examples.tabular_price, "
            "examples.grpc_quickstart, examples.grpc_async",
        ],
        cwd=ROOT,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize("standalone", [False, True])
def test_scripts_use_same_requests_and_preserve_unreported_charges(
    fixture_api, cases, tmp_path, standalone
):
    endpoint, received = fixture_api
    environment = {**os.environ, "MORPHIQ_API_BASE_URL": endpoint, "MORPHIQ_API_KEY": "fixture-key"}
    for module in ("price_european", "price_american", "price_async", "quickstart"):
        if standalone:
            script = tmp_path / (module + ".py")
            shutil.copyfile(ROOT / "examples" / script.name, script)
            command = [sys.executable, str(script)]
        else:
            command = [sys.executable, "-m", "examples." + module]
        result = subprocess.run(
            command,
            cwd=tmp_path if standalone else ROOT,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "not reported" in result.stdout
        assert "fixture-key" not in result.stdout + result.stderr
        expected = cases[:1] if module == "price_european" else cases[1:]
        if module in ("quickstart", "price_async"):
            expected = cases
        for case in expected:
            assert f"Price: {case['response']['result']['price']}" in result.stdout
            assert case["response"]["result"]["model"]["version"] in result.stdout
            assert case["response"]["metadata"]["request_id"] in result.stdout
            assert case["response"]["metadata"]["engines"][0]["revision"] in result.stdout
    assert len(received) == 6
    assert all(request[0] == "/v1/options:price" for request in received)
    assert [request[2]["option"]["exercise_style"] for request in received] == [
        "european",
        "american",
        "european",
        "american",
        "european",
        "american",
    ]
    assert all(request[1] == "Bearer fixture-key" for request in received)


def test_readme_request_and_response_match_executable_example(fixture_api, cases):
    endpoint, received = fixture_api
    readme = (ROOT / "README.md").read_text()
    code = re.search(r"```python\n(.*?)\n```", readme, re.DOTALL)
    documented_response = re.search(r"```json\n(.*?)\n```", readme, re.DOTALL)
    assert code is not None and documented_response is not None
    result = subprocess.run(
        [sys.executable, "-c", code.group(1)],
        cwd=ROOT,
        env={**os.environ, "MORPHIQ_API_BASE_URL": endpoint, "MORPHIQ_API_KEY": "readme-test-key"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert received == [("/v1/options:price", "Bearer readme-test-key", cases[0]["request"])]
    assert json.loads(result.stdout) == json.loads(documented_response.group(1))
    assert json.loads(result.stdout) == cases[0]["response"]
    assert "readme-test-key" not in result.stdout + result.stderr


def test_scripts_report_failures_without_retry(failing_api, tmp_path):
    endpoint, received, expected = failing_api
    for module in (
        "price_european",
        "price_american",
        "price_async",
        "quickstart",
        "greeks",
        "greeks_async",
        "implied_volatility",
        "implied_volatility_async",
        "standard_greeks",
        "implied_greeks",
        "implied_greeks_async",
        "batch_price",
        "batch_price_async",
    ):
        result = subprocess.run(
            [sys.executable, str(ROOT / "examples" / (module + ".py"))],
            cwd=tmp_path,
            env={
                **os.environ,
                "MORPHIQ_API_BASE_URL": endpoint,
                "MORPHIQ_API_KEY": "error-test-key",
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1
        assert expected in result.stderr
        assert "error-test-key" not in result.stdout + result.stderr
        assert "Price:" not in result.stdout
    assert len(received) == 13


@pytest.mark.parametrize("filename", NOTEBOOK_CASES)
def test_generated_notebook_executes_without_source_tree(
    fixture_api,
    cases,
    regime_cases,
    greeks_cases,
    standard_greeks_cases,
    iv_cases,
    implied_greeks_cases,
    batch_cases,
    scenario_cases,
    scenario_quotes,
    tmp_path,
    filename,
):
    endpoint, received = fixture_api
    subprocess.run(
        [sys.executable, "scripts/generate_notebook.py", "--check"], cwd=ROOT, check=True
    )
    notebook_root = ROOT / "notebooks"
    assert {
        path.relative_to(notebook_root).as_posix() for path in notebook_root.rglob("*.ipynb")
    } == set(NOTEBOOK_CASES)
    notebook = nbformat.read(ROOT / "notebooks" / filename, as_version=4)
    nbformat.validate(notebook)
    for cell in notebook.cells:
        if cell.cell_type == "code":
            assert not cell.outputs and cell.execution_count is None
        elif cell.cell_type == "markdown":
            for link in re.findall(r"\]\(([^)]+\.ipynb)\)", cell.source):
                assert (notebook_root / filename).parent.joinpath(link).is_file()
    exercise = workspace_exercise(filename, regime_cases[0]["request"]["prices"])
    if exercise:
        notebook.cells.append(nbformat.v4.new_code_cell(exercise))
    executed = NotebookClient(
        notebook,
        timeout=60,
        kernel_name="python3",
        skip_cells_with_tag="requires-network",
        resources={"metadata": {"path": str(tmp_path)}},
    ).execute(
        env={
            **os.environ,
            "MORPHIQ_API_BASE_URL": endpoint,
            "MORPHIQ_API_KEY": "notebook-fixture-key",
        }
    )
    by_name = {
        case["name"]: case
        for case in cases
        + regime_cases
        + greeks_cases
        + standard_greeks_cases
        + iv_cases
        + implied_greeks_cases
        + batch_cases
        + scenario_cases
        + scenario_quotes
    }
    assert [item[2] for item in received] == [
        by_name[name]["request"] for name in NOTEBOOK_CASES[filename]
    ]
    assert all(item[1] == "Bearer notebook-fixture-key" for item in received)
    assert "notebook-fixture-key" not in json.dumps(executed)
    if NOTEBOOK_CASES[filename]:
        assert "not reported" in json.dumps(executed)


@pytest.mark.parametrize("script", ["batch_price", "batch_price_async"])
def test_batch_examples_are_standalone_and_count_one_request(
    fixture_api, batch_cases, tmp_path, script
):
    endpoint, received = fixture_api
    path = tmp_path / (script + ".py")
    shutil.copyfile(ROOT / "examples" / path.name, path)
    result = subprocess.run(
        [sys.executable, str(path)],
        cwd=tmp_path,
        env={**os.environ, "MORPHIQ_API_BASE_URL": endpoint, "MORPHIQ_API_KEY": "batch-example"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    assert received == [
        ("/v1/options:batch-price", "Bearer batch-example", batch_cases[-1]["request"])
    ]
    assert result.stdout.count("Commercial CU charged:") == 1
    assert "Item 0:" in result.stdout and "Item 1:" in result.stdout
    assert "batch-example" not in result.stdout + result.stderr
