# Worked risk analyses

These self-contained Python scripts answer analytical questions rather than
wrapping a raw endpoint. Inputs are synthetic, not market observations.
The client does no local pricing. Tables and plots use values returned by the API.

Install the SDK from this checkout; plots are an optional dependency:

```sh
python -m pip install -e '.[plots]'
export MORPHIQ_API_KEY="YOUR_API_KEY"
```

Each recipe defaults to **one zero-CU quote and no calculation**.
`--execute` adds exactly one numerical request, capped at that quote's total.
Use `--max-cu N` to choose a different ceiling; it never increases itself.
Quotes reserve neither funds nor capacity. Account entitlements and lower
account limits still apply; a published example does not grant access.
No script retries. Receipts report committed CU, not a net-of-credit balance;
missing receipts remain unreported. See [failure credits](RATE_CARD.md#failures-credits-and-receipts).

## Where does an option position lose value?

[Scenario heatmap](../examples/scenario_heatmap.py) revalues two long synthetic
European calls on a 5 × 5 spot/volatility grid, holding expiry, rate and yield
fixed. One execution evaluates the base and 25 independent points.

```sh
python examples/scenario_heatmap.py
python examples/scenario_heatmap.py --execute --plot scenario-risk.png
```

The table and chart show position P&L in USD, relative to the **base model mark**,
not trade entry. Quantity is two contracts and multiplier is 100. Volatility
is annual decimal volatility; the axis formats it as a percentage.
Row-major order is explicit in request construction. The base-input cell is a
genuine zero; refused or unavailable cells are gray gaps, never zero-valued
results. The script retains the error code and refuses to label a mismatched
response grid. These are conditional model valuations, not forecasts.

## Which positions explain the book's P&L?

[Book risk attribution](../examples/book_risk_attribution.py) builds a
four-position synthetic call spread plus put spread with signed quantities,
100-unit multipliers and two expiries. It applies the scenario's ordered shocks:
spot −10%, volatility +5 percentage points, rate +1 percentage point, then a
one-month roll-down. One execution prices a base and shocked value per position.

```sh
python examples/book_risk_attribution.py
python examples/book_risk_attribution.py --execute --plot book-risk.svg
```

Read the base value, shocked value and P&L table before the three bar charts:
positions, expiry buckets and strike buckets. Each panel separately partitions
the same total P&L; **do not add the panels together**. Strategies can overlap,
so strategy totals are not generally additive either. The service owns the
valuation and attribution; the script only displays them.

All values are USD with no currency conversion, fees or financing. Revaluation
P&L is shocked model value minus base model value, not realized trading P&L.
The full typed request, quote, capped call, result handling and receipts remain
visible in each script, with no repository helper imports.

## Validation

Tests validate request/response shapes against the pinned contract, explicit
quote/execute counts and ceilings, refusal receipts, no replay, optional-import
isolation, real-zero versus failed-cell plotting, grid association and bucket
reconciliation. Chart tests use synthetic values or retained native fixtures,
not another pricing implementation.

## How do IV and Greeks vary across a chain?

[Option-chain analysis](../examples/option_chain_analysis.py) uses five explicitly
invented call premiums at different strikes, with the same one-year expiry and
spot 100 USD. It shows the IV smile, delta, gamma and vega where requested.
No market-data provider or local IV solver is involved.

```sh
python examples/option_chain_analysis.py
python examples/option_chain_analysis.py --execute --plot chain.png
python examples/option_chain_analysis.py --operation implied-volatility --execute
python examples/option_chain_analysis.py --operation greeks --execute
python examples/option_chain_analysis.py --operation standard-greeks --execute
```

Each command makes one quote and, only with `--execute`, one ordered five-item
batch. The four canonical SDK calls and typed envelope constructions are visible.
Implied operations solve each premium's IV; forward Greeks use an assumed 20%
volatility. Do not compare those as if they used identical volatility inputs.
The output retains solver diagnostics, all returned Greeks, unavailable reasons
and per-item refusals. Vega is per unit volatility, not per percentage point.
Failed rows remain gaps in plots, with their original strikes retained.

## What changes when cash dividends are explicit?

[Cash-dividend comparison](../examples/cash_dividend_comparison.py) holds the
finite-difference algorithm constant while comparing no events to two USD 1/share
events at 0.25 and 0.75 years. The synthetic American put has spot/strike 100 USD,
one year remaining, rate 5% and continuous dividend yield zero.

It compares prices at 20% volatility, then IVs under the same invented USD 8
premium. A difference in IV reflects different dividend assumptions, not different
observed premiums or a change from BS1993 to finite difference.

```sh
# Four zero-CU quotes; prints the total conditional execution budget.
python examples/cash_dividend_comparison.py
# Explicit zero budget demonstrates refusal before any numerical execution.
python examples/cash_dividend_comparison.py --execute --max-total-cu 0
```

For execution, replace the zero budget with an amount you choose after reviewing
the four quotes, and optionally add `--plot cash-comparison.png`.
Execution is four sequential single requests; these models do not support batches.
Each call has its own quoted ceiling and receipt. The whole-recipe budget is a
client acceptance check, not a server reservation or transaction: an earlier
successful call remains charged if a later one fails. Nothing is replayed.
The script neither subtracts dividend PV from spot nor substitutes continuous
yield, and it never computes authoritative prices or IV locally.

## Where is a target reached, and what remains unresolved?

[Solver coverage](../examples/solver_coverage.py) constructs explicit price,
signed position-P&L and per-option delta targets. All seven solve coordinates
have visible synthetic bounds. Volatility solves require the delta target;
use the IV operation for a price-for-volatility question.

```sh
python examples/solver_coverage.py
python examples/solver_coverage.py --target price --value 10 --execute --plot target.png
python examples/solver_coverage.py --target pnl --value 0 --coordinate spot --execute
python examples/solver_coverage.py --target delta --value 0.7 --coordinate volatility --execute
```

Each command makes one quote and, only with `--execute`, one capped solve.
No local grid scan, root-finder or hidden re-pricing request is added to draw
the picture. `--max-cu` selects an execution ceiling; evaluation counts are
work evidence, never a multiplier for customer CU charges.

The table exposes every point/interval boundary, bracket/refinement evidence,
sign region, unresolved cell, coverage basis and fixed search profile.
The chart is a **coverage strip, not a target-function curve**. Dashed lines
mark reported point boundaries, shaded intervals are sampled target evidence,
and hatched cells remain unresolved. A missing root under incomplete coverage
is not evidence of no solution. Even resolved coverage is relative to scan
resolution; narrower features can be missed. Unknown evidence variants remain
visible in text and are refused by the chart rather than silently approximated.

Price targets are USD per share. Position P&L uses two contracts, multiplier
100 and the base model mark, not trade entry; delta targets are unscaled
per-option derivatives. `--json` also prints the full response and metadata.

## Interactive companions

The existing [scenario and book workbooks](../notebooks/README.md#scenarios-and-books)
retain editable inputs, separate Quote/Execute controls, raw responses and
receipt history. Each now adds an explicit **Visualize saved result (0 requests)**
action for position contributions, attribution partitions or solve-coverage
evidence. It never calls the API or a local numerical engine. Input edits and
new quote/execution actions clear the visualization; the source request identity
is printed with every view.
