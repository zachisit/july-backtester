"""Which data provider this run uses (#833).

There is no default: ``config.py`` ships with ``"data_provider": ""`` and each
user picks one. Code that needs the provider asks here instead of falling back
to one the user never chose.
"""

NO_PROVIDER_MESSAGE = """\
No data provider is set. Pick where your prices come from:

    yahoo      free, no account or API key
    csv        free, your own CSV files
    parquet    free, your own Parquet files
    polygon    Polygon.io, needs an API key
    norgate    Norgate Data, needs a subscription
    databento  Databento, needs an API key, pay per use

  Set everything up step by step:  python main.py --init
  Pick one for a single run:       python main.py --provider yahoo
  Or set "data_provider" in config.py."""


def configured_provider(config: dict) -> str:
    """The configured provider in lower case, or ``""`` when none is set."""
    return str(config.get("data_provider") or "").strip().lower()


def require_provider(config: dict) -> str:
    """The configured provider; raises ``ValueError`` when none is set."""
    provider = configured_provider(config)
    if not provider:
        raise ValueError(NO_PROVIDER_MESSAGE)
    return provider
