"""Custom exceptions for the wallpapers-drive application."""


class WallpapersDriveError(Exception):
    """Base class for all application-specific errors."""


class ConfigError(WallpapersDriveError):
    """Raised when the configuration is missing or invalid."""


class AuthenticationError(WallpapersDriveError):
    """Raised when Google Drive authentication cannot be completed."""


class NetworkUnavailableError(WallpapersDriveError):
    """Raised when Google Drive cannot be reached due to a network problem."""
