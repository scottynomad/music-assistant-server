"""Constants for the KEXP provider."""

from pathlib import Path

import aiohttp

# KEXP's public playlist service, the one behind the playlist on kexp.org.
PLAYS_URL = "https://api.kexp.org/v2/plays/"
SHOW_URL = "https://api.kexp.org/v2/shows/{show_id}/"

# How many of the latest plays to ask for: the one the listener hears, plus the ones the
# DJ logged since, which the listener only hears after the stream's delay.
PLAYS_LIMIT = 5

# KEXP's Icecast stream, AAC at 160 kbit/s, 44.1 kHz stereo. Its ICY titles name each song
# once the DJ logs it, 10 to 45 seconds after it started, and carry no art or album; during
# an air break they name the host and the program.
STREAM_URL = "https://kexp.streamguys1.com/kexp160.aac"

STATION_ID = "kexp"
STATION_NAME = "KEXP 90.3 FM"
STATION_DESCRIPTION = "Where the Music Matters"
STATION_IMAGE_URL = "https://www.kexp.org/static/assets/img/KEXP_ios_safari_152px.png"

# A gold record, shown for a song the playlist has no album art for. It ships with the
# provider and reaches players through the image proxy, under this path.
NO_ARTWORK_PATH = "kexp://no_artwork.jpg"
NO_ARTWORK_FILE = Path(__file__).parent / "media" / "no_artwork.jpg"

# Seconds the audio trails the playlist: a play's airdate is when it went on air, while
# listeners hear it after the stream's own delay and the buffers of the server and the
# player, about 5 seconds by ear on a Sonos speaker.
STREAM_DELAY = 5

# How often (seconds) the player queue asks for now-playing data while the station plays,
# when nothing asks sooner. The stream names each song once the DJ logged it, and the DJ
# when they talk, and playback reaching such a title asks for an update right then, so this
# only catches what changes without a new title, such as the DJ's notes on a song.
STREAM_METADATA_UPDATE_INTERVAL = 60

# Seconds the latest plays are taken as they are: an update this soon after the last
# request doesn't ask again, unless the stream names a title they don't list.
PLAYS_MAX_AGE = 50

# Seconds between two requests for the latest plays, however often they are wanted.
PLAYS_MIN_INTERVAL = 5

# A title the stream names that the playlist doesn't list yet is asked about every this many
# seconds, for this long, and then left to the regular update: the DJ may log a song a little
# after the stream names it, or not log an air break at all.
UNLISTED_TITLE_INTERVAL = 10
UNLISTED_TITLE_WINDOW = 30

# A song logged this long ago (seconds) is no longer taken for what plays: the show is
# shown instead.
STALE_TRACK_AGE = 16 * 60

# Seconds a show's details are kept: its program, hosts and picture are set before it airs.
SHOW_CACHE_TTL = 6 * 60 * 60

# KEXP publishes its podcasts on Omny: one request lists them all, and each podcast has a feed.
OMNY_ORG_ID = "bad5d079-8dcb-4630-8770-aa090049131d"
OMNY_PROGRAMS_URL = f"https://api.omny.fm/orgs/{OMNY_ORG_ID}/programs"
OMNY_FEED_URL = (
    "https://www.omnycontent.com/d/playlist/{org_id}/{program_id}/{playlist_id}/podcast.rss"
)

# Seconds the list of podcasts is taken as it is: KEXP starts or ends one a few times a year.
# An older list is still shown at once, while it is asked for again.
PODCASTS_CACHE_TTL = 24 * 60 * 60

# Seconds a podcast's feed is kept: KEXP adds an episode at most daily.
PODCAST_FEED_CACHE_TTL = 6 * 60 * 60

# The browse folder that lists the podcasts.
PODCASTS_FOLDER = "podcasts"

# KEXP's list of shows, and the service that names the archive file holding a moment of the
# stream. The archive keeps the stream of the last two weeks, in files of a few hours each.
SHOWS_URL = "https://api.kexp.org/v2/shows/"
ARCHIVE_URL = "https://api.kexp.org/get_streaming_url/"

# Days of past shows to list: the archive keeps two weeks, and a day less keeps the oldest
# show listed still in it.
PAST_SHOW_DAYS = 13

# One request lists the shows of two weeks, about 130.
SHOWS_LIMIT = 500

# Seconds the list of shows is taken as it is: a show runs for hours, and is listed once it
# ended. An older list is still shown at once, while it is asked for again.
SHOWS_CACHE_TTL = 10 * 60

# The archive files are MP3 at a constant 128 kbit/s, so a moment of a file is found by its
# byte: 16000 bytes a second.
ARCHIVE_BITRATE = 128
ARCHIVE_BYTES_PER_SECOND = ARCHIVE_BITRATE * 1000 // 8

# A show runs from one archive file into the next when it ends after the next one starts, so
# it plays from at most this many files.
MAX_ARCHIVE_FILES = 3

# Timeout for the audio of a past show: it plays for hours, and stalls only when the player
# pauses, so only connecting and silence are timed.
ARCHIVE_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=120)
ARCHIVE_CHUNK_SIZE = 64 * 1024

# Times the audio of a past show is asked for again where it stopped, when the connection
# drops without bringing anything, waiting a second before the first and twice as long before
# each next one.
ARCHIVE_RETRIES = 3
ARCHIVE_RETRY_DELAY = 1

# One request holds the plays of a show, about 60 for three hours; a second one is asked for
# only when the first is full.
SHOW_PLAYS_LIMIT = 200
SHOW_PLAYS_PAGES = 2

# Seconds the plays of a past show and its archive files are kept: neither changes once the
# show ended, and the archive keeps a show for two weeks.
PAST_SHOW_CACHE_TTL = 14 * 24 * 60 * 60

# How often (seconds) the player queue asks for the song a past show plays. The show's plays
# are fetched once, so this asks KEXP nothing, and keeps the display up with a seek.
PAST_SHOW_UPDATE_INTERVAL = 5

# The browse folder that lists the programs with past shows.
PAST_SHOWS_FOLDER = "shows"

# Per-request timeout for KEXP's API and Omny.
API_TIMEOUT = aiohttp.ClientTimeout(total=5)

# Requests per period (seconds) to each of KEXP's API and Omny. Neither documents a limit, so
# this is the rate the keyless services of Music Assistant use.
API_RATE_LIMIT = 1
API_RATE_PERIOD = 1.0

# Attempts a request gets when the service fails or does not answer, the first one included.
API_RETRY_ATTEMPTS = 2
