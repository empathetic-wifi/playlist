# Scoring rubric (Jev, TypeSafe System One)

One call per candidate track. The state is the track's tie facts and
catalogue facts, rendered as text. The questions are Noul questions;
each answer is a 0-1 probability.

## State template

    Seed artist: {seed_artist_name}
    Candidate track: "{track_title}" by {track_artists} ({release_date}, {album_type} "{album_name}")
    Connection to the seed artist: {tie_summary}
    Independent ties: {independent_tie_count} (distinct people linking this track's artists to the seed)

`tie_summary` lists each tie fact: person, roles, link types, and the
provenance string (which seed track/release the credit is on).

## Questions

- `related` — "Is this track specifically relevant to understanding
  {seed_artist_name} and their musical universe — through the people
  who made it and its connection to the seed artist — rather than
  being generically similar music?"
- `new` — "Would this track expand the music taste of an average
  listener who likes {seed_artist_name} — is it a discovery for them
  rather than something they have already absorbed?"
- `is_significant` — "Is this track significant in the sense of being
  influential, genre-changing, era-defining, or artist-defining — a
  watershed, a statement, something that put its artist on the map or
  elicited a strong reaction — regardless of commercial
  success or lack thereof?"

## Guidelines given to the scorer (in the state text)

- Multiple independent ties accumulate: a track linked to the seed
  through several different people is more embedded in the seed's
  universe than a track linked through one person.
- One person holding several roles on a single connection is one
  strong tie, not several ties.
- Significance is judged regardless of commercial success or lack thereof.
