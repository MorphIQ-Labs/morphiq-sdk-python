# Analysis workspaces

Open [Start Here](start-here.ipynb), choose a workspace, and run all cells once.
Use the controls to load data and run an analysis; no code edits are required.

| Workspace | Tools | API requests per action |
| --- | --- | --- |
| [Available models](pricing/models.ipynb) | Public capabilities, canonical operation ids, constraints, validity contracts and engine versions; no key needed | Load: 1 free request |
| [Standard Greeks](pricing/standard-five.ipynb) | BSM/BS1993 inputs, price, five primary sensitivities, unavailable reasons and CU | Calculate: 1 |
| [Account status and usage](cost/account.ipynb) | Account status, plan limits, funding and lifetime usage | Refresh sends one zero-CU read |
| [Cost quotation](cost/quotation.ipynb) | Account rates, synthetic option inputs, conditional quote, editable execution ceiling | Rate card: 1 utility; quote: 1 utility; execute: 1 capped pricing request |
| [Option pricing](pricing/options.ipynb) | European/American and model selectors, call/put, option inputs, automatic Yahoo daily/intraday underlying prices, comparison table, all-ten-Greeks panel, implied-volatility solver, implied Greeks from a premium, session CU ledger, spot-sensitivity chart | Price: 1; price + Greeks: 1; solve IV: 1; analyze premium: 1; sensitivity: 1 batch of 9 items |
| [Regime analysis](regime/identification.ipynb) | Ticker and interval selection, one-click Yahoo history download and analysis, price-history chart, latest regime assessment, score charts, provenance | Analyze: 1 |

Setup, control changes and Yahoo downloads make no MorphIQ requests. Data stays
in memory. Run `docker compose up --build`, or install `.[notebooks]` and open
JupyterLab. Set `MORPHIQ_API_KEY` before startup, or use the masked prompt.
See [the notebook guide](../docs/NOTEBOOKS.md) for environment and persistence.

These notebooks are analysis tools. The Python scripts in `examples/` separately
demonstrate SDK usage. Notebook code is self-contained and can be expanded for
inspection. Committed notebooks contain no executed outputs or widget state.

`python scripts/generate_notebook.py --check` verifies the start page and clean
notebooks. Tests exercise widget actions against synthetic contract fixtures,
including input conversion, scenario ordering, failure handling and stale-data clearing.

## Scenarios and books

All five workspaces below include a **Visualize saved result (0 requests)**
action. It reads the last completed response without re-pricing or replaying a
calculation. Input edits and new Quote/Execute actions clear the old chart.
Scenario views retain failed-point gaps; book explanation shows separate
position/expiry/strike partitions; solve views distinguish reported boundaries
from unresolved coverage without drawing an invented target-function curve.

- [options.revalue](scenarios/revalue.ipynb): editable JSON inputs, separate Quote and Execute actions,
  full result and charge receipts.
- [options.solve_scenario](scenarios/solve.ipynb): editable JSON inputs, separate Quote and Execute actions,
  full result and charge receipts.
- [books.revalue](books/revalue.ipynb): editable JSON inputs, separate Quote and Execute actions,
  full result and charge receipts.
- [books.explain](books/explain.ipynb): editable JSON inputs, separate Quote and Execute actions,
  full result and charge receipts.
- [books.solve_scenario](books/solve.ipynb): editable JSON inputs, separate Quote and Execute actions,
  full result and charge receipts.
