import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_each_network_calls_exactly_one_rpc():
    for name in ("bep20_verifier", "polygon_verifier", "plasma_verifier"):
        mod = load(name)
        calls = []
        mod._rpc_call = lambda url, method, params: calls.append((url, method, params)) or "0x1"
        assert mod._rpc_any("eth_chainId", []) == "0x1"
        assert len(calls) == 1
        assert calls[0][0] == mod.RPC_URL


def test_no_quorum_dependency():
    for name in ("bep20_verifier", "polygon_verifier", "plasma_verifier"):
        mod = load(name)
        mod._rpc_call = lambda url, method, params: None
        assert mod._rpc_any("eth_getTransactionReceipt", ["0x" + "1" * 64]) is None
