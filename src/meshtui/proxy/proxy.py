"""Main proxy daemon for MeshCore TCP Proxy."""

import asyncio
import logging
from typing import Optional

from .config import ProxyConfig
from .backends import Backend
from .backends.serial import SerialBackend
from .tcp_server import TCPServer

logger = logging.getLogger("meshcore.proxy")


class MeshCoreTCPProxy:
    """Main proxy daemon coordinating backend and TCP server.

    Responsibilities:
    - Initialize backend (Serial/BLE) and TCP server
    - Forward frames bidirectionally between backend and TCP clients
    - Handle connection lifecycle and errors
    """

    def __init__(self, config: ProxyConfig):
        """Initialize proxy.

        Args:
            config: Proxy configuration
        """
        self.config = config
        self.backend: Optional[Backend] = None
        self.tcp_server: Optional[TCPServer] = None
        self.running = False
        self._reconnect_task: Optional[asyncio.Task] = None

        logger.info("MeshCore TCP Proxy initialized")
        logger.debug(str(config))

    async def start(self):
        """Start the proxy daemon.

        This is the main entry point that:
        1. Initializes the backend
        2. Connects to the device
        3. Starts the TCP server
        4. Runs until stopped
        """
        try:
            self.running = True

            # Initialize backend
            logger.info(f"Initializing {self.config.backend_type} backend...")
            self.backend = self._create_backend()

            # Set up frame callback: backend → TCP clients
            self.backend.set_frame_callback(self._handle_backend_frame)
            if hasattr(self.backend, "set_disconnect_callback"):
                self.backend.set_disconnect_callback(self._on_backend_disconnect)

            # Start the TCP server first so clients can connect (and wait)
            # while the device connection is being established or retried.
            logger.info(
                f"Starting TCP server on {self.config.listen_host}:{self.config.listen_port}..."
            )
            self.tcp_server = TCPServer(
                self.config.listen_host,
                self.config.listen_port,
                frame_callback=self._handle_tcp_frame,
                max_clients=self.config.max_clients,
            )
            await self.tcp_server.start()

            # Connect to device, honoring the reconnect configuration
            logger.info("Connecting to device...")
            if not await self._connect_with_retry():
                logger.error("Failed to connect to device, giving up")
                return False

            logger.info("Device connected successfully")

            logger.info("=" * 60)
            logger.info("🚀 MeshCore TCP Proxy is running!")
            logger.info(f"   Backend: {self.config.backend_type}")
            if self.config.backend_type == "serial":
                logger.info(f"   Serial: {self.config.serial_port}")
            else:
                logger.info(f"   BLE: {self.config.ble_address}")
            logger.info(f"   TCP Server: {self.config.listen_host}:{self.config.listen_port}")
            logger.info("=" * 60)

            # Keep running until stopped
            while self.running:
                await asyncio.sleep(1)
            return True

        except KeyboardInterrupt:
            logger.info("Received interrupt signal")
            return False
        except Exception as e:
            logger.error(f"Proxy error: {e}", exc_info=True)
            return False
        finally:
            await self.stop()

    async def stop(self):
        """Stop the proxy daemon gracefully."""
        if not self.running:
            return

        logger.info("Shutting down proxy...")
        self.running = False

        # Cancel any pending backend reconnect first
        task = self._reconnect_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            self._reconnect_task = None

        # Stop TCP server
        if self.tcp_server:
            await self.tcp_server.stop()

        # Disconnect backend
        if self.backend:
            await self.backend.disconnect()

        logger.info("Proxy stopped")

    async def _connect_with_retry(self) -> bool:
        """Connect to the backend, retrying per the reconnect configuration.

        Returns:
            True once connected, False if connecting ultimately failed
            (auto_reconnect disabled, attempt budget exhausted, or stopped).
        """
        attempts = 0
        while self.running:
            if await self.backend.connect():
                return True

            attempts += 1
            if not self.running:
                return False
            if not self.config.auto_reconnect:
                return False
            if (
                self.config.max_reconnect_attempts
                and attempts >= self.config.max_reconnect_attempts
            ):
                logger.error(
                    f"Giving up after {attempts} failed connection attempts"
                )
                return False

            logger.warning(
                f"Device connect failed (attempt {attempts}), "
                f"retrying in {self.config.reconnect_delay}s..."
            )
            await self._sleep_while_running(self.config.reconnect_delay)
        return False

    async def _sleep_while_running(self, delay: float):
        """Sleep up to delay seconds, waking early when stop() is called."""
        waited = 0.0
        while self.running and waited < delay:
            step = min(0.5, delay - waited)
            await asyncio.sleep(step)
            waited += step

    def _on_backend_disconnect(self):
        """Backend lost its device connection; schedule a reconnect."""
        if not self.running or not self.config.auto_reconnect:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        logger.warning("Device disconnected, will reconnect...")
        self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self):
        """Reconnect to the backend after a mid-run disconnect."""
        attempts = 0
        try:
            while self.running:
                attempts += 1
                if await self.backend.connect():
                    logger.info("Device reconnected successfully")
                    return
                if not self.running:
                    return
                if (
                    self.config.max_reconnect_attempts
                    and attempts >= self.config.max_reconnect_attempts
                ):
                    logger.error(
                        f"Giving up after {attempts} failed reconnect attempts, shutting down"
                    )
                    # Let start()'s main loop notice and run cleanup.
                    self.running = False
                    return
                logger.warning(
                    f"Reconnect attempt {attempts} failed, "
                    f"retrying in {self.config.reconnect_delay}s..."
                )
                await self._sleep_while_running(self.config.reconnect_delay)
        finally:
            if self._reconnect_task is asyncio.current_task():
                self._reconnect_task = None

    def _create_backend(self) -> Backend:
        """Create backend based on configuration.

        Returns:
            Backend instance

        Raises:
            ValueError: If backend type is invalid
        """
        if self.config.backend_type == "serial":
            return SerialBackend(
                self.config.serial_port,
                self.config.serial_baudrate
            )
        elif self.config.backend_type == "ble":
            # TODO: Implement BLE backend in Phase 3
            raise NotImplementedError("BLE backend not yet implemented")
        else:
            raise ValueError(f"Unknown backend type: {self.config.backend_type}")

    async def _handle_backend_frame(self, frame: bytes):
        """Handle frame received from backend device.

        Forwards frame to all connected TCP clients.

        Args:
            frame: Frame payload from device
        """
        if self.config.log_frames:
            logger.debug(f"Backend → TCP: {frame.hex()} ({len(frame)} bytes)")

        if self.tcp_server:
            await self.tcp_server.broadcast_frame(frame)

    async def _handle_tcp_frame(self, frame: bytes):
        """Handle frame received from TCP client.

        Forwards frame to backend device.

        Args:
            frame: Frame payload from TCP client
        """
        if self.config.log_frames:
            logger.debug(f"TCP → Backend: {frame.hex()} ({len(frame)} bytes)")

        if self.backend:
            await self.backend.send_frame(frame)
