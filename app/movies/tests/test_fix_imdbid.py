from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from accounts.models import CustomUser
from lists.models import Item, List
from movies import embeddings, tmdb
from movies.models import Actor, Director, Genre, Movie, MoviePlot, PlotSource

from .factories import MovieFactory, MoviePlotFactory
from .test_fetch_plots import PLOT, FakeWeb

OLD, NEW = "tt0000001", "tt0000002"


@pytest.fixture
def web(monkeypatch):
    return FakeWeb(monkeypatch)


def run(*args):
    out = StringIO()
    call_command("fix_imdbid", *args, stdout=out, stderr=StringIO())
    return out.getvalue().strip().splitlines()


@pytest.fixture
def movie(fake_tmdb, web):
    """The movie at OLD, with one of everything that points at it."""
    movie = MovieFactory(
        imdbid=OLD, title="Heat", slug="heat", tmdb_id=1, review=[90, 80]
    )
    movie.genre.add(Genre.objects.create(name="Crime"))
    movie.director.add(Director.objects.create(name="Michael Mann"))
    movie.actors.add(Actor.objects.create(name="Al Pacino"))
    MoviePlotFactory(movie=movie, source=PlotSource.OMDB, text="Wrong film.")
    owner = CustomUser.objects.create_user(
        username="u", email="u@example.com", password="pw"
    )
    Item.objects.create(_list=List.objects.create(owner=owner, name="l"), movie=movie)
    return movie


def test_moves_the_movie_and_everything_pointing_at_it(movie):
    lines = run(OLD, NEW)

    assert lines[0] == (
        f"moved {OLD} -> {NEW}: actors 1, director 1, genre 1, item 1, "
        "plot_data 1, reviews 2"
    )
    assert not Movie.objects.filter(imdbid=OLD).exists()
    moved = Movie.objects.get(imdbid=NEW)
    assert (moved.title, moved.slug, moved.writer) == ("Heat", "heat", movie.writer)
    assert [g.name for g in moved.genre.all()] == ["Crime"]
    assert [d.name for d in moved.director.all()] == ["Michael Mann"]
    assert [a.name for a in moved.actors.all()] == ["Al Pacino"]
    assert sorted(r.score for r in moved.reviews.all()) == [80, 90]
    assert Item.objects.get().movie_id == NEW
    assert MoviePlot.objects.get().movie_id == NEW


def test_maps_only_the_moved_movie_to_tmdb_again(movie, fake_tmdb):
    MovieFactory(imdbid="tt9999999", tmdb_id=None)
    fake_tmdb.find[NEW] = tmdb.TMDBMatch(id=949, poster_path="/heat.jpg")

    run(OLD, NEW)

    moved = Movie.objects.get(imdbid=NEW)
    assert (moved.tmdb_id, moved.poster_path) == (949, "/heat.jpg")
    assert fake_tmdb.calls == [("find", NEW)]


def test_no_tmdb_match_clears_the_old_mapping(movie, fake_tmdb):
    run(OLD, NEW)

    moved = Movie.objects.get(imdbid=NEW)
    assert (moved.tmdb_id, moved.poster_path) == (None, None)


def test_refetches_the_plot_and_reembeds_it(movie, web):
    web.article(Movie(imdbid=NEW), "Heat (1995 film)", 42)

    run(OLD, NEW)

    plot = MoviePlot.objects.get(movie_id=NEW)
    assert (plot.source, plot.text, plot.source_revid) == (
        PlotSource.WIKIPEDIA,
        PLOT,
        42,
    )
    assert plot.embedded_text_hash == embeddings.text_hash(PLOT)
    assert plot.model_name == embeddings.MODEL_NAME
    assert plot.premise_embedding is not None


def test_unknown_old_id_changes_nothing(fake_tmdb, web):
    MovieFactory(imdbid="tt0000003")

    with pytest.raises(CommandError, match=f"No movie has IMDb ID {OLD}"):
        run(OLD, NEW)
    assert list(Movie.objects.values_list("imdbid", flat=True)) == ["tt0000003"]
    assert fake_tmdb.calls == []


def test_new_id_already_taken_changes_nothing(movie, fake_tmdb):
    MovieFactory(imdbid=NEW)

    with pytest.raises(CommandError, match="already exists"):
        run(OLD, NEW)
    assert Movie.objects.get(imdbid=OLD).slug == "heat"
    assert MoviePlot.objects.get().movie_id == OLD
    assert fake_tmdb.calls == []


@pytest.mark.parametrize(
    "args", [("tt0000001", "tt0000001"), ("tt0000001", "0000002"), ("x", NEW)]
)
def test_bad_ids_are_rejected(db, args):
    with pytest.raises(CommandError):
        run(*args)


def test_a_failed_refresh_step_keeps_the_move_and_says_what_to_rerun(
    movie, monkeypatch, web
):
    def not_configured():
        raise tmdb.TMDBNotConfigured("TMDB_READ_TOKEN is not set")

    monkeypatch.setattr(tmdb, "get_tmdb_client", not_configured)
    web.article(Movie(imdbid=NEW), "Heat (1995 film)", 42)

    with pytest.raises(CommandError, match="map_tmdb_ids failed. Re-run"):
        run(OLD, NEW)
    assert MoviePlot.objects.get(movie_id=NEW).source_revid == 42
    assert Movie.objects.get(imdbid=NEW).tmdb_id is None
