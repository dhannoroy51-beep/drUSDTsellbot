import unittest
from unittest.mock import patch

import bep20_verifier as verifier


class RPCQuorumNormalizationTests(unittest.TestCase):
    def test_transaction_optional_provider_fields_do_not_break_quorum(self):
        base = {
            "hash": "0x" + "a" * 64,
            "blockHash": "0x" + "b" * 64,
            "blockNumber": "0x10",
            "from": "0x" + "1" * 40,
            "to": "0x" + "2" * 40,
            "value": "0x0",
            "input": "0x",
            "nonce": "0x1",
            "chainId": "0x38",
        }
        enriched = dict(base, type="0x2", gas="0x5208", accessList=[])
        with patch.object(verifier, "RPC_URLS", ("rpc-a", "rpc-b")), \
             patch.object(verifier, "_rpc_call", side_effect=[base, enriched]):
            self.assertEqual(verifier._rpc_any("eth_getTransactionByHash", [base["hash"]]), base)

    def test_receipt_optional_fields_do_not_break_quorum(self):
        log = {
            "address": "0x" + "3" * 40,
            "topics": ["0x" + "4" * 64],
            "data": "0x01",
            "transactionHash": "0x" + "a" * 64,
            "blockHash": "0x" + "b" * 64,
            "logIndex": "0x0",
        }
        a = {"transactionHash": log["transactionHash"], "blockHash": log["blockHash"],
             "blockNumber": "0x10", "status": "0x1", "logs": [log]}
        b = dict(a, effectiveGasPrice="0x123", cumulativeGasUsed="0x5208")
        b["logs"] = [dict(log, transactionIndex="0x0", transactionLogIndex="0x0")]
        with patch.object(verifier, "RPC_URLS", ("rpc-a", "rpc-b")), \
             patch.object(verifier, "_rpc_call", side_effect=[a, b]):
            self.assertEqual(verifier._rpc_any("eth_getTransactionReceipt", [log["transactionHash"]]), a)

    def test_different_transaction_value_does_not_reach_quorum(self):
        a = {"hash": "0x" + "a" * 64, "blockHash": "0x" + "b" * 64,
             "blockNumber": "0x10", "from": "0x" + "1" * 40,
             "to": "0x" + "2" * 40, "value": "0x1", "input": "0x", "nonce": "0x1"}
        b = dict(a, value="0x2")
        with patch.object(verifier, "RPC_URLS", ("rpc-a", "rpc-b")), \
             patch.object(verifier, "_rpc_call", side_effect=[a, b]):
            with self.assertRaises(verifier.RPCUnavailable):
                verifier._rpc_any("eth_getTransactionByHash", [a["hash"]])

    def test_block_number_uses_lowest_provider_height(self):
        with patch.object(verifier, "RPC_URLS", ("rpc-a", "rpc-b")), \
             patch.object(verifier, "_rpc_call", side_effect=["0x100", "0x102"]):
            self.assertEqual(verifier._rpc_any("eth_blockNumber", []), "0x100")


if __name__ == "__main__":
    unittest.main()
