"""Build an sdist and wheel, then verify an isolated wheel installation."""

from __future__ import annotations

import os
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import tomllib
import venv
import zipfile
from email.parser import BytesParser
from pathlib import Path


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    expected_version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    with tempfile.TemporaryDirectory(prefix="morphiq-sdk-package-") as directory:
        temporary = Path(directory)
        artifacts = temporary / "dist"
        # With no target flags, build creates the sdist, then builds its wheel.
        subprocess.run(
            [sys.executable, "-m", "build", "--outdir", str(artifacts), str(root)],
            check=True,
        )
        wheels = list(artifacts.glob("*.whl"))
        sources = list(artifacts.glob("*.tar.gz"))
        if len(wheels) != 1 or len(sources) != 1:
            raise RuntimeError("Expected exactly one wheel and one source distribution")

        project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
        license_text = (root / "LICENSE").read_bytes()
        dist_info = f"morphiq_sdk-{expected_version}.dist-info"
        with zipfile.ZipFile(wheels[0]) as wheel:
            metadata = BytesParser().parsebytes(wheel.read(f"{dist_info}/METADATA"))
            assert metadata["License-Expression"] == project["license"]
            assert metadata.get_all("License-File") == ["LICENSE"]
            assert wheel.read(f"{dist_info}/licenses/LICENSE") == license_text
        with tarfile.open(sources[0]) as source:
            source_license = source.extractfile(f"morphiq_sdk-{expected_version}/LICENSE")
            assert source_license is not None and source_license.read() == license_text
            source_metadata = source.extractfile(f"morphiq_sdk-{expected_version}/PKG-INFO")
            assert source_metadata is not None
            metadata = BytesParser().parsebytes(source_metadata.read())
            assert metadata["License-Expression"] == project["license"]
            assert metadata.get_all("License-File") == ["LICENSE"]
        print("Wheel and sdist contain matching license metadata and text")

        installation = temporary / "installed"
        venv.EnvBuilder(with_pip=True).create(installation)
        python = installation / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run(
            [str(python), "-m", "pip", "install", str(wheels[0])],
            cwd=temporary,
            check=True,
        )
        subprocess.run(
            [
                str(python),
                "-I",
                "-c",
                "from importlib.metadata import version; "
                "from importlib.resources import files; "
                "import morphiq_sdk, morphiq_sdk_yahoo, sys; "
                "from importlib.util import find_spec; "
                "assert find_spec('yfinance') is None and find_spec('pandas') is None; "
                "assert find_spec('grpc') is None; "
                "assert 'yfinance' not in sys.modules and 'pandas' not in sys.modules; "
                "assert 'grpc' not in sys.modules;\n"
                "try:\n"
                "    morphiq_sdk.MorphIQ(api_key='package-test', protocol='grpc')\n"
                "except ImportError as error:\n"
                "    assert 'morphiq-sdk[grpc]' in str(error)\n"
                "else:\n"
                "    raise AssertionError('gRPC worked without optional dependencies')\n"
                "from morphiq_sdk import PriceProvider; "
                "provider: PriceProvider = morphiq_sdk_yahoo.YahooPriceProvider(); "
                "from datetime import date;\n"
                "try:\n"
                "    provider.history('SPY', start=date(2026, 1, 5), end=date(2026, 1, 7))\n"
                "except ImportError as error:\n"
                "    assert 'market-data' in str(error)\n"
                "else:\n"
                "    raise AssertionError('Yahoo worked without optional dependencies')\n"
                "from morphiq_sdk.pandas import workflow_to_frames;\n"
                "with morphiq_sdk.MorphIQ(api_key='package-test') as client:\n"
                "    workflow = client.options.price_workflow([], chunk_size=1)\n"
                "    workflow.run()\n"
                "    try:\n"
                "        workflow_to_frames(workflow)\n"
                "    except ImportError as error:\n"
                "        assert 'morphiq-sdk[pandas]' in str(error)\n"
                "    else:\n"
                "        raise AssertionError('DataFrame conversion worked without pandas')\n"
                "assert morphiq_sdk.__version__ == sys.argv[1]; "
                "assert morphiq_sdk.__version__ == version('morphiq-sdk'); "
                "assert files('morphiq_sdk').joinpath('py.typed').is_file(); "
                "assert files('morphiq_sdk').joinpath('_grpc_descriptor.bin').is_file(); "
                "assert files('morphiq_sdk_yahoo').joinpath('py.typed').is_file(); "
                "print('Isolated wheel import and typing marker verified:', "
                "morphiq_sdk.__version__)",
                expected_version,
            ],
            cwd=temporary,
            check=True,
        )

        # Check the optional extra independently of the notebook/Yahoo environment.
        subprocess.run(
            [str(python), "-m", "pip", "install", f"{wheels[0]}[pandas]"],
            cwd=temporary,
            check=True,
        )
        subprocess.run(
            [
                str(python),
                "-I",
                "-c",
                textwrap.dedent("""\
                import json
                import sys
                from importlib.util import find_spec
                from pathlib import Path
                from morphiq_sdk import (
                    MorphIQ, OptionsBatchPriceResponse, OptionsBatchGreeksResponse,
                    OptionsBatchImpliedVolatilityResponse, OptionsBatchImpliedGreeksResponse,
                    OptionsBatchStandardGreeksResponse,
                )
                from morphiq_sdk.pandas import batch_to_frames, workflow_to_frames
                assert find_spec('yfinance') is None
                assert 'pandas' not in sys.modules
                cases = json.loads(Path(sys.argv[1]).read_text())['cases']
                types = (OptionsBatchPriceResponse, OptionsBatchGreeksResponse,
                         OptionsBatchImpliedVolatilityResponse,
                         OptionsBatchImpliedGreeksResponse)
                for cls, case in zip(types, cases):
                    body = case['response']
                    body['metadata']['billing'] = {'charged_cu': 2**100}
                    frames = batch_to_frames(
                        cls.model_validate(body), identifiers=[1, None, 2**100]
                    )
                    assert frames.results['outcome'].tolist() == body['results']
                    assert frames.results['identifier'].tolist() == [1, None, 2**100]
                    assert frames.total_charged_cu == 2**100
                    assert frames.requests.loc[0, 'charged_cu'] == 2**100
                with MorphIQ(api_key='package-test') as client:
                    workflow = client.options.price_workflow([], chunk_size=1)
                    workflow.run()
                    frames = workflow_to_frames(workflow)
                    assert frames.results.empty and frames.requests.empty
                    assert frames.total_charged_cu == 0
                standard = json.loads(Path(sys.argv[2]).read_text())['cases'][0]['response']
                body = {'metadata': standard['metadata'], 'results': [
                    {'index': 0, 'status': 'success', 'result': standard['result']}
                ]}
                frames = batch_to_frames(OptionsBatchStandardGreeksResponse.model_validate(body))
                assert frames.results['outcome'].tolist() == body['results']
                print('Isolated pandas extra and all five batch conversions verified')
                """),
                str(root / "tests/fixtures/batch.json"),
                str(root / "tests/fixtures/standard_greeks.json"),
            ],
            cwd=temporary,
            check=True,
        )

        # Check the optional gRPC extra in the isolated wheel environment.
        subprocess.run(
            [str(python), "-m", "pip", "install", f"{wheels[0]}[grpc]"],
            cwd=temporary,
            check=True,
        )
        subprocess.run(
            [
                str(python),
                "-I",
                "-c",
                textwrap.dedent("""\
                import json
                import sys
                from pathlib import Path
                from morphiq_sdk import MorphIQ, OptionsPriceResponse
                from morphiq_sdk._grpc import decode_response, encode_request

                case = json.loads(Path(sys.argv[1]).read_text())['cases'][0]
                assert encode_request('AccountServiceGetRequest', {}) == b''
                usage = {'settled_cu_all_time': 2**64 - 1}
                raw_usage = encode_request('AccountUsage', usage)
                decoded = decode_response('AccountUsage', raw_usage)
                assert decoded['settled_cu_all_time'] == 2**64 - 1
                raw_req = encode_request('PriceRequest', case['request'])
                assert decode_response('PriceRequest', raw_req) == case['request']
                raw_res = encode_request('PriceResponse', case['response'])
                parsed = OptionsPriceResponse.model_validate(
                    decode_response('PriceResponse', raw_res)
                )
                assert parsed.model_dump(exclude_unset=True) == case['response']
                with MorphIQ(
                    api_key='package-test',
                    base_url='http://127.0.0.1:50051',
                    protocol='grpc',
                ):
                    pass
                print('Isolated gRPC extra and descriptor transcoding verified')
                """),
                str(root / "tests/fixtures/pricing.json"),
            ],
            cwd=temporary,
            check=True,
        )


if __name__ == "__main__":
    main()
