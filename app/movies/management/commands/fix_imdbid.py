"""Move a movie to a corrected IMDb ID, then refresh what depends on the ID.

imdbid is Movie's primary key, so it can't be updated in place. Instead a copy
of the movie is saved under the new ID, every row that points at the old one
(reviews, list items, the plot and the genre, director and actor links) is
repointed, and the old movie is deleted, all in one transaction. The slug is
kept, so links to the movie still work.

The TMDB ID, poster path and plot were found through the wrong ID, so the
new movie is mapped to TMDB again, its plot is re-fetched and both its
vectors are re-embedded. Those steps run after the move is committed: if one
fails, the move stands and the command says what to re-run.
"""

import re
from argparse import ArgumentTypeError

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from movies import tmdb
from movies.models import Movie
from movies.tmdb_mapping import map_tmdb_ids

IMDB_ID = re.compile(r"tt\d{7,}")


def imdb_id(value):
    if not IMDB_ID.fullmatch(value):
        raise ArgumentTypeError(f"{value!r} is not an IMDb ID like tt0113277")
    return value


def move_movie(old_id, new_id):
    """Move the movie at old_id to new_id; return the rows moved, by relation."""
    with transaction.atomic():
        try:
            movie = Movie.objects.select_for_update().get(imdbid=old_id)
        except Movie.DoesNotExist:
            raise CommandError(f"No movie has IMDb ID {old_id}.")
        if Movie.objects.filter(imdbid=new_id).exists():
            raise CommandError(
                f"A movie with IMDb ID {new_id} already exists, so {old_id} can't "
                "be moved to it."
            )

        # The slug is unique: free it so the new row can take it over.
        Movie.objects.filter(imdbid=old_id).update(slug=None)
        movie.imdbid = new_id
        # Found through the wrong ID: cleared so map_tmdb_ids looks it up again.
        movie.tmdb_id = movie.poster_path = movie.no_poster_checked_at = None
        movie._state.adding = True
        movie.save(force_insert=True)

        # Every foreign key to Movie, including the hidden ones on the
        # many-to-many tables, so a relation added later moves too.
        m2m_names = {f.remote_field.through: f.name for f in Movie._meta.many_to_many}
        moved = {}
        for rel in Movie._meta.get_fields(include_hidden=True):
            if not (rel.auto_created and not rel.concrete):
                continue
            if not (rel.one_to_many or rel.one_to_one):
                continue
            name = m2m_names.get(rel.related_model, rel.get_accessor_name())
            moved[name] = rel.related_model._base_manager.filter(
                **{rel.field.name: old_id}
            ).update(**{rel.field.name: new_id})

        Movie.objects.filter(imdbid=old_id).delete()
    return moved


class Command(BaseCommand):
    help = (
        "Move a movie, with its genres, plot, reviews and list entries, to a "
        "corrected IMDb ID. Then map it to TMDB again, re-fetch its plot and "
        "re-embed it."
    )

    def add_arguments(self, parser):
        parser.add_argument("old_imdbid", type=imdb_id)
        parser.add_argument("new_imdbid", type=imdb_id)

    def handle(self, *args, old_imdbid, new_imdbid, **options):
        if old_imdbid == new_imdbid:
            raise CommandError("The old and new IMDb IDs are the same.")

        moved = move_movie(old_imdbid, new_imdbid)
        counts = ", ".join(f"{name} {n}" for name, n in sorted(moved.items()))
        self.stdout.write(f"moved {old_imdbid} -> {new_imdbid}: {counts}")

        failed = []
        try:
            result = map_tmdb_ids(sleep=0, imdbids=[new_imdbid])
        except tmdb.TMDBNotConfigured as e:
            self.stderr.write(f"map_tmdb_ids: {e}. Set TMDB_READ_TOKEN.")
            failed.append("map_tmdb_ids")
        else:
            self.stdout.write(f"map_tmdb_ids: {result}")
            if result.failed:
                failed.append("map_tmdb_ids")

        for command in ("fetch_plots", "build_plot_embeddings"):
            self.stdout.write(f"{command}:")
            try:
                call_command(
                    command,
                    imdbid=[new_imdbid],
                    force=True,
                    stdout=self.stdout,
                    stderr=self.stderr,
                )
            except CommandError as e:
                self.stderr.write(f"{command}: {e}")
                failed.append(command)

        if failed:
            reruns = "; ".join(
                (
                    "python manage.py map_tmdb_ids"
                    if command == "map_tmdb_ids"
                    else f"python manage.py {command} --imdbid {new_imdbid} --force"
                )
                for command in failed
            )
            raise CommandError(
                f"The movie was moved to {new_imdbid}, but {', '.join(failed)} "
                f"failed. Re-run: {reruns}"
            )
