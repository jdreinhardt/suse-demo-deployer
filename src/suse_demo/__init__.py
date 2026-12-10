"""Deploys demo environments from one YAML file per environment.

See docs/DESIGN.md for the model: environments, components, stages, actions.
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("suse-demo-deployer")
except PackageNotFoundError:  # running from a checkout that was never installed
    __version__ = "0.0.0+unknown"
