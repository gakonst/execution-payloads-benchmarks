"""
Reth-based compressor that uses an external reth node with engine_getPayloadV4Hacked.
This avoids the need to spin up Nethermind docker containers.
"""
import json
from pathlib import Path
from typing import Any

from expb.configs.networks import Network
from expb.logging import Logger
from expb.payloads.utils.engine import RPCError, engine_request
from expb.payloads.utils.jwt import JWTProvider


class RethCompressor:
    """
    Compressor that uses an external reth node instead of Nethermind docker.
    
    Requires reth to be running with the Testing module enabled (--http.api testing)
    which exposes engine_getPayloadV4Hacked on the auth RPC port.
    """
    
    def __init__(
        self,
        network: Network,
        compression_factor: int,
        target_gas_limit: int,
        reth_engine_url: str,
        reth_jwt_secret_file: Path,
        input_payloads_file: Path,
        output_payloads_dir: Path,
        include_blobs: bool = False,
        skip_gas_increase: bool = False,
        logger: Logger = Logger(),
    ) -> None:
        self._network = network
        self._compression_factor = compression_factor
        self._target_gas_limit = target_gas_limit
        self._include_blobs = include_blobs
        self._skip_gas_increase = skip_gas_increase
        
        self._reth_engine_url = reth_engine_url
        self._jwt_provider = JWTProvider(reth_jwt_secret_file)
        
        self._input_payloads_file = input_payloads_file
        if not self._input_payloads_file.exists():
            raise ValueError(f"Input payloads file does not exist: {input_payloads_file}")
        
        output_payloads_dir.mkdir(parents=True, exist_ok=True)
        self._output_payloads_file = output_payloads_dir / "payloads.jsonl"
        self._output_fcus_file = output_payloads_dir / "fcus.jsonl"
        
        self._logger = logger

    def compress_payloads(self) -> None:
        """Main entry point for payload compression."""
        self._logger.info(
            "Starting reth-based payload compression",
            engine_url=self._reth_engine_url,
            compression_factor=self._compression_factor,
        )
        
        # Verify reth is accessible
        self._wait_for_reth()
        
        # Start compression
        self._start_payloads_compression()
        
        self._logger.info("Payloads compression completed successfully")

    def _wait_for_reth(self) -> None:
        """Verify reth engine API is accessible."""
        self._logger.info("Verifying reth engine API is accessible")
        try:
            result = engine_request(
                self._reth_engine_url,
                self._jwt_provider,
                {"jsonrpc": "2.0", "method": "eth_blockNumber", "params": [], "id": 1},
            )
            block_num = int(result, 16)
            self._logger.info("Reth engine API accessible", latest_block=block_num)
        except Exception as e:
            self._logger.error("Failed to connect to reth engine API", error=str(e))
            raise

    def _start_payloads_compression(self) -> None:
        """Process input payloads and create compressed megablocks."""
        self._logger.info("Starting payloads compression")
        
        with self._input_payloads_file.open("r") as f:
            payloads_to_compress = []
            current_block = -1
            prev_method = ""
            
            for line in f:
                payload_data = json.loads(line)
                
                # Get starting block number
                if current_block < 0:
                    starting_block = int(payload_data["params"][0]["blockNumber"], 16)
                    method = payload_data["method"]
                    
                    if self._skip_gas_increase:
                        current_block = starting_block
                        self._logger.info("Skipping gas limit increase", starting_block=starting_block)
                    else:
                        current_block = self._increase_gas_limit(starting_block, method)
                
                # Check for hard fork (method change)
                if prev_method and payload_data["method"] != prev_method:
                    self._compress_batch(current_block, payloads_to_compress)
                    current_block += 1
                    payloads_to_compress = []
                
                payloads_to_compress.append(payload_data)
                prev_method = payload_data["method"]
                
                # Compress when batch is full
                if len(payloads_to_compress) >= self._compression_factor:
                    self._compress_batch(current_block, payloads_to_compress)
                    current_block += 1
                    payloads_to_compress = []
            
            # Handle remaining payloads
            if payloads_to_compress:
                self._compress_batch(current_block, payloads_to_compress)
        
        self._logger.info("Done compressing payloads")

    def _increase_gas_limit(self, starting_block: int, method: str) -> int:
        """Generate empty blocks to increase gas limit to target."""
        self._logger.info(
            "Increasing gas limit to target",
            target_gas_limit=self._target_gas_limit,
        )
        
        hacked_method = method.replace("new", "get") + "Hacked"
        current_gas_limit = 0
        current_block = starting_block
        
        while current_gas_limit < self._target_gas_limit:
            try:
                # Generate empty payload
                result = engine_request(
                    self._reth_engine_url,
                    self._jwt_provider,
                    {"id": current_block, "jsonrpc": "2.0", "method": hacked_method, "params": [[]]},
                )
                
                exec_payload = result["executionPayload"]
                exec_requests = result.get("executionRequests", [])
                
                payload_req, fcu_req = self._generate_requests(
                    current_block, method, exec_payload, exec_requests
                )
                
                # Send payload and FCU
                engine_request(self._reth_engine_url, self._jwt_provider, payload_req)
                engine_request(self._reth_engine_url, self._jwt_provider, fcu_req)
                
                # Get current gas limit
                latest = engine_request(
                    self._reth_engine_url,
                    self._jwt_provider,
                    {"id": 1, "jsonrpc": "2.0", "method": "eth_getBlockByNumber", "params": ["latest", False]},
                )
                current_gas_limit = int(latest["gasLimit"], 16)
                
                if current_block % 1000 == 0 or current_block == starting_block:
                    self._logger.info(
                        "Gas limit progress",
                        block=current_block,
                        current=current_gas_limit,
                        target=self._target_gas_limit,
                    )
                
                # Write to output
                self._write_output(payload_req, fcu_req)
                current_block += 1
                
            except RPCError as e:
                self._logger.error("Failed to increase gas limit", error=e.error)
                raise
        
        self._logger.info("Target gas limit reached", block=current_block - 1)
        return current_block

    def _compress_batch(self, block_number: int, payloads: list[dict]) -> None:
        """Compress a batch of payloads into a single megablock."""
        # Collect transactions
        txs = []
        for payload in payloads:
            for tx in payload["params"][0].get("transactions", []):
                if not isinstance(tx, str):
                    continue
                if not self._include_blobs and tx.startswith("0x03"):
                    continue
                txs.append(tx)
        
        range_start = int(payloads[0]["params"][0]["blockNumber"], 16)
        range_end = int(payloads[-1]["params"][0]["blockNumber"], 16)
        
        self._logger.info(
            "Compressing batch",
            block=block_number,
            txs=len(txs),
            range=f"{range_start}..{range_end}",
        )
        
        method = payloads[0]["method"]
        hacked_method = method.replace("new", "get") + "Hacked"
        
        try:
            result = engine_request(
                self._reth_engine_url,
                self._jwt_provider,
                {"id": block_number, "jsonrpc": "2.0", "method": hacked_method, "params": [txs]},
            )
        except RPCError as e:
            self._logger.error("Failed to create megablock", error=e.error)
            raise
        
        exec_payload = result["executionPayload"]
        exec_requests = result.get("executionRequests", [])
        
        payload_req, fcu_req = self._generate_requests(
            block_number, method, exec_payload, exec_requests
        )
        
        # Send to reth to advance state
        try:
            engine_request(self._reth_engine_url, self._jwt_provider, payload_req)
            engine_request(self._reth_engine_url, self._jwt_provider, fcu_req)
        except RPCError as e:
            self._logger.error("Failed to apply megablock", error=e.error)
            raise
        
        # Get actual gas used
        latest = engine_request(
            self._reth_engine_url,
            self._jwt_provider,
            {"id": 1, "jsonrpc": "2.0", "method": "eth_getBlockByNumber", "params": ["latest", False]},
        )
        payload_req["gasUsed"] = int(latest["gasUsed"], 16)
        
        self._logger.info(
            "Megablock created",
            block=block_number,
            gas_used=payload_req["gasUsed"],
            txs_included=len(exec_payload.get("transactions", [])),
        )
        
        self._write_output(payload_req, fcu_req)

    def _generate_requests(
        self,
        block_number: int,
        method: str,
        execution_payload: dict[str, Any],
        execution_requests: list[str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Generate newPayload and FCU requests from execution payload."""
        params = [execution_payload]
        
        if method in ("engine_newPayloadV3", "engine_newPayloadV4"):
            params.append([])  # versioned hashes
            params.append(execution_payload["parentHash"])  # parent beacon block root
        
        if method == "engine_newPayloadV4":
            params.append(execution_requests or [])
        
        payload_request = {
            "id": block_number,
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }
        
        fcu_method = "engine_forkchoiceUpdatedV3" if "V4" in method or "V3" in method else "engine_forkchoiceUpdatedV2"
        fcu_request = {
            "id": block_number,
            "jsonrpc": "2.0",
            "method": fcu_method,
            "params": [{
                "headBlockHash": execution_payload["blockHash"],
                "safeBlockHash": "0x" + "0" * 64,
                "finalizedBlockHash": "0x" + "0" * 64,
            }],
        }
        
        return payload_request, fcu_request

    def _write_output(self, payload_req: dict, fcu_req: dict) -> None:
        """Write requests to output files."""
        with self._output_payloads_file.open("a") as f:
            f.write(json.dumps(payload_req) + "\n")
        with self._output_fcus_file.open("a") as f:
            f.write(json.dumps(fcu_req) + "\n")
