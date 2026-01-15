from pathlib import Path
from typing import Optional

import typer
from typing_extensions import Annotated

from expb.configs.defaults import (
    DOCKER_CONTAINER_DEFAULT_CPUS,
    DOCKER_CONTAINER_DEFAULT_MEM_LIMIT,
)
from expb.configs.networks import Network
from expb.logging import setup_logging
from expb.payloads import Compressor
from expb.payloads.compressor import RethCompressor

app = typer.Typer()


@app.command()
def compress_payloads(
    input_payloads_file: Annotated[
        Path, typer.Option(help="Input payloads jsonl file")
    ],
    output_payloads_dir: Annotated[
        Path,
        typer.Option(
            help="Output directory for compressed payloads and forkchoice messages"
        ),
    ],
    # Reth options (preferred - no docker required)
    reth_engine_url: Annotated[
        Optional[str],
        typer.Option(
            help="Reth engine API URL (e.g., http://localhost:8551). If provided, uses reth instead of Nethermind docker."
        ),
    ] = None,
    reth_jwt_secret: Annotated[
        Optional[Path],
        typer.Option(help="Path to JWT secret file for reth auth RPC"),
    ] = None,
    # Nethermind options (legacy - requires docker)
    nethermind_snapshot_dir: Annotated[
        Optional[Path], typer.Option(help="Nethermind snapshot directory (required if not using reth)")
    ] = None,
    nethermind_docker_image: Annotated[
        Optional[str], typer.Option(help="Nethermind docker image (required if not using reth)")
    ] = None,
    # Common options
    network: Annotated[Network, typer.Option(help="Network")] = Network.MAINNET,
    compression_factor: Annotated[int, typer.Option(help="Compression factor (blocks per megablock)")] = 2,
    target_gas_limit: Annotated[
        int, typer.Option(help="Target gas limit for compressed blocks")
    ] = 4000000000,  # 4 Giga gas
    skip_gas_increase: Annotated[
        bool, typer.Option(help="Skip gas limit increase phase (use current chain gas limit)")
    ] = False,
    cpu_count: Annotated[
        int, typer.Option(help="CPU count for the Nethermind container")
    ] = DOCKER_CONTAINER_DEFAULT_CPUS,
    mem_limit: Annotated[
        str, typer.Option(help="Memory limit for the Nethermind container")
    ] = DOCKER_CONTAINER_DEFAULT_MEM_LIMIT,
    include_blobs: Annotated[
        bool, typer.Option(help="Include blob transactions in compressed payloads")
    ] = False,
    log_level: Annotated[
        str, typer.Option(help="Log level (DEBUG, INFO, WARNING)")
    ] = "INFO",
) -> None:
    """
    Compress execution payloads into megablocks.
    
    Supports two backends:
    
    1. RETH (recommended): Use --reth-engine-url and --reth-jwt-secret
       Requires reth running with Testing module (--http.api testing)
       
    2. NETHERMIND (legacy): Use --nethermind-snapshot-dir and --nethermind-docker-image
       Requires docker and a Nethermind snapshot
    """
    logger = setup_logging(log_level)
    
    # Determine which backend to use
    use_reth = reth_engine_url is not None
    use_nethermind = nethermind_snapshot_dir is not None or nethermind_docker_image is not None
    
    if use_reth and use_nethermind:
        raise typer.BadParameter(
            "Cannot specify both reth and nethermind options. Choose one backend."
        )
    
    if use_reth:
        if not reth_jwt_secret:
            raise typer.BadParameter(
                "--reth-jwt-secret is required when using --reth-engine-url"
            )
        
        logger.info(
            "Using reth backend for compression",
            engine_url=reth_engine_url,
            compression_factor=compression_factor,
        )
        
        compressor = RethCompressor(
            network=network,
            compression_factor=compression_factor,
            target_gas_limit=target_gas_limit,
            reth_engine_url=reth_engine_url,
            reth_jwt_secret_file=reth_jwt_secret,
            input_payloads_file=input_payloads_file,
            output_payloads_dir=output_payloads_dir,
            include_blobs=include_blobs,
            skip_gas_increase=skip_gas_increase,
            logger=logger,
        )
    else:
        # Nethermind backend
        if not nethermind_snapshot_dir or not nethermind_docker_image:
            raise typer.BadParameter(
                "Either provide --reth-engine-url OR both --nethermind-snapshot-dir and --nethermind-docker-image"
            )
        
        logger.info(
            "Using Nethermind docker backend for compression",
            nethermind_snapshot_dir=nethermind_snapshot_dir,
            nethermind_docker_image=nethermind_docker_image,
            compression_factor=compression_factor,
        )
        
        compressor = Compressor(
            network=network,
            cpu_count=cpu_count,
            mem_limit=mem_limit,
            compression_factor=compression_factor,
            target_gas_limit=target_gas_limit,
            nethermind_snapshot_dir=nethermind_snapshot_dir,
            nethermind_docker_image=nethermind_docker_image,
            input_payloads_file=input_payloads_file,
            output_payloads_dir=output_payloads_dir,
            include_blobs=include_blobs,
            logger=logger,
        )
    
    compressor.compress_payloads()
