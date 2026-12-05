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
