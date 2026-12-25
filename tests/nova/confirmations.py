"""Compile the payment functions from the TypeScript guide using local dependencies."""

import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


PAYMENT_FUNCTIONS = ("deposit", "privateTransfer", "payWithTestUsdc", "waitForSuccess")


def payment_source(guide):
    blocks = re.findall(r"^```typescript\n(.*?)^```", guide, re.M | re.S)
    selected = []
    for name in PAYMENT_FUNCTIONS:
        matches = [block for block in blocks if f"export async function {name}(" in block]
        if len(matches) != 1:
            raise ValueError(f"Expected one {name} example in the TypeScript guide")
        selected.append(matches[0])
    return "\n".join(block for block in blocks if block in selected)


def compile_guide(guide, typescript):
    modules = typescript.resolve().parent
    options = {
        "strict": True,
        "noEmitOnError": True,
        "target": "ES2022",
        "module": "ESNext",
        "moduleResolution": "bundler",
        "customConditions": ["browser"],
        "lib": ["ES2022", "DOM"],
        "types": ["node"],
        "typeRoots": [(modules / "@types").as_posix()],
        "baseUrl": modules.as_posix(),
        "paths": {
            "@horizen/vela-common-ts": ["@horizen/vela-common-ts/dist/index.d.ts"],
            "ethers": ["ethers/lib.esm/index.d.ts"],
        },
    }
    source = payment_source(guide.read_text(encoding="utf-8"))
    with TemporaryDirectory() as work:
        directory = Path(work)
        (directory / "payments.ts").write_text(source, encoding="utf-8")
        config = {"compilerOptions": options, "files": ["payments.ts"]}
        (directory / "tsconfig.json").write_text(json.dumps(config), encoding="utf-8")
        try:
            subprocess.run(
                ["node", typescript.resolve() / "bin/tsc", "-p", directory],
                cwd=directory, check=True, timeout=60,
            )
        except subprocess.SubprocessError as error:
            raise RuntimeError("Could not compile the TypeScript payment examples") from error
        return (directory / "payments.js").read_bytes()


def confirmation_files(guide, typescript, wasm, *, mock=None, disconnect=None):
    modules = typescript.resolve().parent
    payments = compile_guide(guide, typescript)
    if mock is not None and not re.search(rb"^export class PaymentTimeout\b", payments, re.M):
        mode = f"--usdc-{disconnect}-recovery" if disconnect else "--usdc-recovery"
        raise ValueError(f"{mode} requires a TypeScript guide exporting PaymentTimeout")
    if disconnect == "rpc" and not re.search(rb"^export class PaymentInterrupted\b", payments, re.M):
        raise ValueError("--usdc-rpc-recovery requires a TypeScript guide exporting PaymentInterrupted")
    if disconnect == "preparation" and not re.search(rb"^export class TransferPreparationInterrupted\b", payments, re.M):
        raise ValueError("--usdc-preparation-recovery requires a guide exporting TransferPreparationInterrupted")
    if disconnect in ("hash", "restart", "broadcast"):
        mode = f"--usdc-{disconnect}-recovery"
        if not re.search(rb"^export class ReceiptInterrupted\b", payments, re.M):
            raise ValueError(f"{mode} requires a TypeScript guide exporting ReceiptInterrupted")
        if not re.search(rb"\.submitRequest\s*\(", payments):
            raise ValueError(f"{mode} requires a TypeScript guide using submitRequest")
    if disconnect in ("restart", "broadcast"):
        exports = re.findall(rb"^export async function (\w+)\(", payments, re.M)
        for name in PAYMENT_FUNCTIONS:
            if name.encode() not in exports:
                raise ValueError(f"{mode} requires a TypeScript guide exporting {name}")
    script = "usdc_recovery.mjs" if mock is not None else "confirmations.mjs"
    files = {
        script: Path(__file__).with_name(script).read_bytes(),
        "nova_client.mjs": Path(__file__).with_name("nova_client.mjs").read_bytes(),
        "payment_app.wasm": wasm,
        "payments.js": payments,
        "package.json": b'{"type":"module"}',
    }
    if mock is not None:
        files["mock.hex"] = mock
    if disconnect:
        helper = {
            "rpc": "rpc_disconnect.mjs",
            "preparation": "rpc_disconnect.mjs",
            "hash": "receipt_disconnect.mjs",
            "restart": "restart_payment.mjs",
            "broadcast": "restart_payment.mjs",
        }[disconnect]
        files[helper] = Path(__file__).with_name(helper).read_bytes()
        if disconnect == "broadcast":
            files["broadcast_recovery.mjs"] = Path(__file__).with_name("broadcast_recovery.mjs").read_bytes()
    # Ship just the browser bundles used by the guide, without mounting the host.
    for name, bundle in (("ethers", "ethers.min.js"), ("@horizen/vela-common-ts", "index.js")):
        prefix = f"node_modules/{name}/"
        files[prefix + "index.js"] = (modules / name / "dist" / bundle).read_bytes()
        files[prefix + "package.json"] = b'{"type":"module","main":"index.js"}'
    return files
