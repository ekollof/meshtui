"""TCP server for MeshCore TCP Proxy."""

import asyncio
import logging
from typing import Dict, Optional, Callable, Awaitable

from .framing import DEVICE_TO_HOST, encode_frame, parse_frames

logger = logging.getLogger("meshcore.proxy.tcp")


class TCPServer:
    """TCP server for accepting client connections.

    Handles multiple client connections and frame forwarding using the
    MeshCore framing protocol (0x3C + size + payload).
    """

    def __init__(
        self,
        host: str,
        port: int,
        frame_callback: Optional[Callable[[bytes], Awaitable[None]]] = None,
        max_clients: int = 0,
        broadcast_timeout: float = 5.0,
    ):
        """Initialize TCP server.

        Args:
            host: Listen address (0.0.0.0 = all interfaces)
            port: Listen port
            frame_callback: Callback for frames received from clients
            max_clients: Maximum concurrent clients (0 = unlimited)
            broadcast_timeout: Seconds to wait for a slow client before
                dropping it during broadcast
        """
        self.host = host
        self.port = port
        self.frame_callback = frame_callback
        self.max_clients = max_clients
        self.broadcast_timeout = broadcast_timeout
        self.server = None
        self.clients: Dict[asyncio.StreamReader, asyncio.StreamWriter] = {}

        logger.info(f"TCP server initialized: {host}:{port}")

    async def start(self):
        """Start TCP server and listen for connections."""
        try:
            self.server = await asyncio.start_server(
                self._handle_client,
                self.host,
                self.port
            )

            addr = self.server.sockets[0].getsockname()
            logger.info(f"TCP server listening on {addr[0]}:{addr[1]}")

        except Exception as e:
            logger.error(f"Failed to start TCP server: {e}")
            raise

    async def stop(self):
        """Stop TCP server and close all connections."""
        logger.info("Stopping TCP server...")

        # Close all client connections
        for writer in list(self.clients.values()):
            try:
                writer.close()
                await writer.wait_closed()
            except Exception as e:
                logger.error(f"Error closing client connection: {e}")

        self.clients.clear()

        # Stop server
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            logger.info("TCP server stopped")

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        """Handle individual TCP client connection.

        Args:
            reader: Stream reader for client
            writer: Stream writer for client
        """
        addr = writer.get_extra_info('peername')
        logger.info(f"New client connected: {addr}")

        if self.max_clients and len(self.clients) >= self.max_clients:
            logger.warning(
                f"Rejecting client {addr}: already at "
                f"max_clients={self.max_clients}"
            )
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            return

        self.clients[reader] = writer

        try:
            # Buffer + parse_frames resyncs on the frame marker, so split,
            # coalesced, or slightly garbled streams recover instead of
            # dropping the client at the first bad byte.
            buffer = b""
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break

                frames, buffer = parse_frames(buffer + chunk)
                for frame in frames:
                    logger.debug(f"Received frame from {addr}: {len(frame)} bytes")
                    if self.frame_callback:
                        await self.frame_callback(frame)

        except asyncio.IncompleteReadError:
            logger.info(f"Client {addr} disconnected (incomplete read)")
        except ConnectionResetError:
            logger.info(f"Client {addr} connection reset")
        except Exception as e:
            logger.error(f"Error handling client {addr}: {e}")
        finally:
            # Cleanup
            if reader in self.clients:
                del self.clients[reader]

            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

            logger.info(f"Client disconnected: {addr}")

    async def _drop_client(self, reader, writer):
        """Forget and close a client connection."""
        if reader in self.clients:
            del self.clients[reader]
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass

    async def broadcast_frame(self, frame: bytes):
        """Send frame to all connected clients.

        Clients are written to concurrently each with a drain timeout, so
        one slow or dead client cannot stall delivery to the others.
        """
        if not self.clients:
            logger.debug("No clients connected, frame not sent")
            return

        # Device → host uses 0x3E. meshcore.tcp_cx.handle_rx() looks for
        # that marker and ignores 0x3C-wrapped replies (see issue #11).
        pkt = encode_frame(frame, DEVICE_TO_HOST)

        logger.debug(f"Broadcasting frame to {len(self.clients)} client(s): {len(frame)} bytes")

        async def _send(writer):
            writer.write(pkt)
            await asyncio.wait_for(writer.drain(), timeout=self.broadcast_timeout)

        items = list(self.clients.items())
        results = await asyncio.gather(
            *(_send(writer) for _, writer in items),
            return_exceptions=True,
        )
        for (reader, writer), result in zip(items, results):
            if isinstance(result, Exception):
                logger.error(f"Failed to send to client: {result}")
                await self._drop_client(reader, writer)

    def set_frame_callback(self, callback: Callable[[bytes], Awaitable[None]]):
        """Set callback for frames received from clients.

        Args:
            callback: Async function called with frame payload
        """
        self.frame_callback = callback

    def get_client_count(self) -> int:
        """Get number of connected clients.

        Returns:
            Client count
        """
        return len(self.clients)
