"""Every source the archive collects, in the order they run."""

from importlib.resources import files

from .http import Http
from .model import Source
from .sources import elexon, ieso, neso, regelleistung, smard


def reserve_nodes() -> tuple[str, ...]:
    lines = files("power_archive").joinpath("reserve_nodes.txt").read_text().splitlines()
    return tuple(line.strip() for line in lines if line.strip() and not line.startswith("#"))


def all_sources(http: Http) -> list[Source]:
    # Ontario goes first because its files expire.
    return [*ieso.sources(http, reserve_nodes()), *elexon.sources(http), *neso.sources(http),
            *smard.sources(http), *regelleistung.sources(http)]
