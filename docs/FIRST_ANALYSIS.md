# Your first option analysis

Value one synthetic European call, read its five standard Greeks, and chart how
its value changes as the underlying price moves. Then change volatility and run
the analysis again. The [standalone script](../examples/option_sensitivity.py)
uses the published **morphiq-sdk 0.3.3**; it needs no editable checkout, market-data
subscription, pandas or notebook server. Python 3.11 or newer is required.

## Install and get access

Create an account at the [developer portal](https://developers.morphiqlabs.com/account),
verify your email, set up your plan and create an API key. Keep the **secret**,
not its public key ID. A newly created key can take a few minutes to activate.
Do not put the secret in the script or share it with support.

Create a directory for this analysis. In that directory, on macOS/Linux:

```sh
python3 --version
python3 -m venv .venv
source .venv/bin/activate
python -m pip install "morphiq-sdk[plots]==0.3.3"
export MORPHIQ_API_KEY="YOUR_API_KEY_SECRET"
curl -fL https://raw.githubusercontent.com/MorphIQ-Labs/morphiq-sdk-python/492c432a778c1d402119cbb7c654f3a480b6f54b/examples/option_sensitivity.py -o option_sensitivity.py
```

On Windows PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install "morphiq-sdk[plots]==0.3.3"
$env:MORPHIQ_API_KEY = "YOUR_API_KEY_SECRET"
Invoke-WebRequest https://raw.githubusercontent.com/MorphIQ-Labs/morphiq-sdk-python/492c432a778c1d402119cbb7c654f3a480b6f54b/examples/option_sensitivity.py -OutFile option_sensitivity.py
```

`python3 --version` must report 3.11 or newer before you create the environment.
The macOS system `python3` (from the Xcode Command Line Tools) is 3.9 and cannot
install the SDK. Install a current Python from [python.org](https://www.python.org/downloads/)
or your package manager, then use that interpreter by name, for example
`python3.13 -m venv .venv`. On Windows, `py -3 --version` shows the version `py -3` selects.

In the commands below, Windows users can replace `python` with
`.\.venv\Scripts\python.exe`; activation is not required. To skip charts, install
`morphiq-sdk==0.3.3` instead and omit `--plot`. The downloaded file is pinned to an
exact source revision. Inspect it before running; request construction and
response handling are visible in this single file.

`MorphIQ()` uses the environment key and `https://api.morphiqlabs.com`. If you
previously configured `MORPHIQ_API_BASE_URL`, remove that override to use the
public service. The SDK does not automatically load a `.env` file.

## Quote, then run

First get the cost of the two calculations:

```sh
python option_sensitivity.py
```

This sends **two quote requests and no numerical calculation**. The recorded
example quoted 2 CU for price plus standard Greeks and 9 CU for the nine-item
price batch. Your returned quote and account limits apply; 11 CU is an observed
total, not a fixed price promise. CU means compute units.

To accept a total execution budget of 11 CU and save the chart:

```sh
python option_sensitivity.py --execute --max-total-cu 11 --plot sensitivity.png
```

This command sends **two fresh quotes followed by two sequential calculations**.
If the fresh quotes exceed your budget, it stops before either calculation.
Each calculation carries its own quoted CU ceiling. Quotes do not reserve a
price or guarantee admission, and the pair of calculations is not atomic: the
baseline can succeed even if the batch is refused. The script prints each
receipt immediately and never retries automatically.

Running both commands therefore sends four quotes and two calculations in total.
Quotes reported zero charge in the recorded run. Only a receipt's
`metadata.billing.charged_cu` reports a committed commercial charge; a missing
field means **not reported**, never zero. Count the batch receipt once, not once
per point. See [quotes and billing](RATE_CARD.md) for the accounting contract.

Open `sensitivity.png` in your usual image viewer. The console also contains the
price, Greeks, all nine rows, model/version, API/engine identity, contract digest,
request IDs and reported charges.

## Understand the result

The example fixes these assumptions:

| Input | Value and convention |
| --- | --- |
| Option | European call: exercise only at expiry |
| Spot and strike | Both USD 100; the sweep changes only spot from USD 80 to 120 |
| Time to expiry | 1.0 year from valuation; no calendar dates or day-count conversion |
| Risk-free rate | 0.05, an annual continuously compounded rate |
| Dividend yield | 0.0, a continuous yield; no discrete cash events |
| Volatility | 0.20, annual volatility as a decimal |
| Model | Explicit `black_scholes_merton` |
| Value | USD per share; no contract multiplier or position quantity |

The baseline uses `client.options.standard_greeks(...)`, which already returns
both price and sensitivities. A separate single-price request is unnecessary.
The sweep uses `client.options.batch_price(...)`; each row holds expiry,
volatility, rate, yield, strike and model constant.

The [recorded synthetic response](../tests/fixtures/option_sensitivity.json)
returned the following values (rounded here for reading):

| Quantity | Value | Interpretation |
| --- | ---: | --- |
| Price | 10.4505835722 | Model value in USD per share |
| Delta | 0.6368306512 | Local change in option value per USD 1 change in spot |
| Gamma | 0.0187620173 | Local change in delta per USD 1 change in spot |
| Theta | -6.4140275464 | Time sensitivity per year |
| Vega | 37.5240346917 | Sensitivity per 1.0 change in decimal volatility |
| Rho | 53.2324815454 | Sensitivity per 1.0 change in decimal rate |

A one-percentage-point volatility move is `0.01`, so the local vega estimate of
the value change is approximately `37.524 × 0.01 = USD 0.375` per share. Greeks
describe local sensitivity; a larger move should be repriced. Theta is not
automatically a daily figure, and the SDK applies no calendar convention.
For a contract with a 100-share multiplier, multiply the per-share value by 100
explicitly; this example does not assume that convention. See [Greek units](GREEKS.md#units).

The chart contains nine returned model prices. Its connecting lines are visual
guides between samples. Failed or unrecognized batch outcomes remain gaps and
produce a nonzero exit status; they are not converted into zero prices. The
spot-100 point is the same input as the baseline. The script prints their
difference, which was exactly zero in the recording. A nonzero difference is a
reason to compare the returned model and engine identities before using the run.

These are synthetic model valuations under constant-volatility BSM assumptions,
not observed option quotes or a forecast of future returns. This workflow does
not model an American exercise right, discrete dividends or a changing volatility
surface. Changing the exercise style or model requires checking
[operation support](MODELS.md), not just changing a label on the plot.

## Change one assumption

Quote the same option at 30% annual volatility:

```sh
python option_sensitivity.py --volatility 0.30
```

After reviewing the quote, run again with an explicit budget:

```sh
python option_sensitivity.py --volatility 0.30 --execute --max-total-cu 11 --plot sensitivity-30.png
```

Compare the price at spot 100 and the two curves. Which input changed, which
inputs stayed fixed, and why is the full price change different from multiplying
the original vega by `0.10`? The second command creates a separate result; it does
not relabel the original chart. Each rerun makes the requests described above.

For interactive controls, the existing
[option-pricing workspace](../notebooks/pricing/options.ipynb) offers price/Greeks
and a spot sweep. Its setup and request counts are documented separately in the
[notebook guide](NOTEBOOKS.md).

## If a step fails

| Symptom | Next step |
| --- | --- |
| `No matching distribution found for morphiq-sdk` | Python is older than 3.11. Delete `.venv` and recreate it with Python 3.11 or newer. |
| Missing key | Set `MORPHIQ_API_KEY` in the same terminal that runs Python. The script stops before sending any request. |
| Key contains whitespace | Copy the secret again without spaces or a trailing newline. |
| HTTP 401 | Check that you copied the secret, the key is active and activation has completed. |
| HTTP 402 or 403 | Check the account allowance, plan and operation entitlement in the portal. |
| HTTP 429 | The script prints the service's `Retry-After` when one is sent. Wait at least that long and rerun only when you choose to; it never retries. |
| Invalid volatility | Use a finite nonnegative decimal, such as `0.20`; domain refusals include the service's code/detail. |
| Unsupported model/operation | Check the model capability guide and the reported field; this recipe selects BSM explicitly. |
| Budget refused | Review the fresh quote. Increase the budget only if you accept it. |
| Chart path refused | Name a file in an existing, writable folder with an image extension such as `.png`. This is checked before any request. |
| Missing plotting dependency | Install `"morphiq-sdk[plots]==0.3.3"` in the same environment, or omit `--plot`. |
| Timeout or invalid response | Keep earlier receipts and the request ID. Execution/charges may be unknown; do not assume a free retry. |
| One refused point | Read that row's error; the remaining values stay visible and the chart has a gap. |

For support, share the error code, SDK version and request ID, never your secret.
When finished, remove the key from this terminal with `unset MORPHIQ_API_KEY`
(PowerShell: `Remove-Item Env:MORPHIQ_API_KEY`).
