"""The Recipe protocol (DESIGN.md §6). Case recipes live in this package's other modules.

A recipe builds rows the generic generator cannot reach by sampling: small graphs (a sidecar, its
candidate winners and the edge that already exists), writer epochs, shapes a ``[[need]]`` names.
It is called once per ``[[need]] {recipe, shape | shapes, min | min_per_shape}`` of a declaration:

* ``name``: the name a ``[[need]]`` uses;
* ``tables``: the qualified tables it may return rows for (anything else is a RecipeError);
* ``plant(ctx, need) -> list[Row | Plant | (table, values)]``: the rows to ADD. ``ctx`` is a
  :class:`qworld.generator.GenerationContext`: the inputs, the entity pools (``ctx.pool``,
  ``ctx.ghosts``), deterministic ``ctx.rng(...)`` / ``ctx.uuid(...)``, ``ctx.value(...)`` for a
  generic value, ``ctx.plant(...)`` to build a row. It never exposes a generic row: recipes run
  before any is drawn, so they cannot remove or alter one. A returned row whose primary key equals
  an oracle plant's or another recipe row's is a RecipeError (recipes only add rows). Columns a
  row leaves out are filled by the generator; the values it gives are loaded exactly;
* optional ``latent(row) -> dict``: latent facts to record with each row it returned (writer
  epoch, shape class, graph role), merged into the row's ledger latent;
* optional ``writers(ctx) -> list[WriterStep]``: writes a live writer makes between reruns
  (DESIGN.md §11 ``[run]``), for the rehearsal to replay.

Nothing here imports the generator at runtime (it imports recipes, not the other way round).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Protocol, Sequence, runtime_checkable

if TYPE_CHECKING:  # pragma: no cover
    from ..generator import GenerationContext, Plant
    from ..model import Row


@dataclass(frozen=True)
class Need:
    """A declaration's ``[[need]]``: which recipe, which shapes, how many of each."""

    recipe: str
    shapes: tuple[str, ...] = ()
    min: int = 1
    raw: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, need: Mapping[str, Any]) -> "Need":
        """Accept ``shape`` or ``shapes``, and ``min`` or ``min_per_shape``."""
        recipe = need.get("recipe")
        if not isinstance(recipe, str) or not recipe:
            raise ValueError("a [[need]] must name a recipe")
        shapes = need.get("shapes", need.get("shape", ()))
        if isinstance(shapes, str):
            shapes = (shapes,)
        minimum = need.get("min", need.get("min_per_shape", 1))
        if not isinstance(minimum, int) or minimum < 1:
            raise ValueError("a [[need]]'s min must be a positive integer")
        return cls(recipe=recipe, shapes=tuple(str(s) for s in shapes), min=minimum, raw=dict(need))


@dataclass(frozen=True)
class WriterStep:
    """One write a live writer makes between reruns: SQL to run in the world, and when."""

    name: str
    sql: str
    after_run: int = 1  # run it after this many applies of the change
    latent: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class Recipe(Protocol):
    """See the module docstring. ``latent`` and ``writers`` are optional."""

    name: str
    tables: Sequence[str]

    def plant(self, ctx: "GenerationContext", need: Mapping[str, Any]) -> "Iterable[Row | Plant | tuple]":
        ...


class Registry:
    """Recipes by name (a recipe module registers its recipes here)."""

    def __init__(self) -> None:
        self._recipes: dict[str, Recipe] = {}

    def register(self, recipe: Recipe) -> Recipe:
        if not isinstance(recipe, Recipe):
            raise TypeError(f"{recipe!r} does not implement the Recipe protocol (name, tables, plant)")
        if recipe.name in self._recipes:
            raise ValueError(f"recipe {recipe.name!r} is already registered")
        self._recipes[recipe.name] = recipe
        return recipe

    def get(self, name: str) -> Recipe:
        try:
            return self._recipes[name]
        except KeyError:
            raise KeyError(f"no recipe named {name!r}") from None

    def for_needs(self, needs: Iterable[Mapping[str, Any]]) -> list[Recipe]:
        """The registered recipes the needs name (KeyError for a name with none)."""
        out: list[Recipe] = []
        for need in needs:
            recipe = self.get(Need.from_mapping(need).recipe)
            if recipe not in out:
                out.append(recipe)
        return out

    def names(self) -> list[str]:
        return sorted(self._recipes)


#: The registry case recipes add themselves to.
REGISTRY = Registry()

__all__ = ["Need", "REGISTRY", "Recipe", "Registry", "WriterStep"]
