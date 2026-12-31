"""Backend interfaces for MeshCore TCP Proxy."""

from abc import ABC, abstractmethod
from typing import Callable, Awaitable


class Backend(ABC):
    """Abstract backend interface for MeshCore device connections."""

    # Optional: called (synchronously) when an established connection is lost
    # outside of disconnect(), e.g. a USB device being unplugged.
    disconnect_callback = None

    def set_disconnect_callback(self, callback):
        """Set callback invoked when the device connection is lost."""
        self.disconnect_callback = callback

    @abstractmethod
    async def connect(self) -> bool:
        """Connect to device.

        Returns:
            True if connection successful, False otherwise
        """
        pass

    @abstractmethod
    async def disconnect(self):
        """Disconnect from device."""
        pass

    @abstractmethod
    async def send_frame(self, frame: bytes):
        """Send frame to device.

        Args:
            frame: Frame payload (without 0x3C header)
        """
        pass

    @abstractmethod
    def set_frame_callback(self, callback: Callable[[bytes], Awaitable[None]]):
        """Set callback for received frames.

        Args:
            callback: Async function called with frame payload
        """
        pass

    @abstractmethod
    def is_connected(self) -> bool:
        """Check connection status.

        Returns:
            True if connected, False otherwise
        """
        pass
