# KEXP

Plays [KEXP 90.3 FM](https://www.kexp.org), the listener-powered station from Seattle, as a radio
station. The stream is KEXP's AAC stream at 160 kbit/s (44.1 kHz stereo). Its ICY titles name
each song, but carry no art, album or show, so what plays comes from the station's public
playlist service (`https://api.kexp.org/v2/`), the one behind the playlist on kexp.org.

The provider also lists the podcasts KEXP publishes, such as Live on KEXP and The Runcast, under
a Podcasts folder next to the station, and the shows of the last two weeks under Past shows,
played from KEXP's archive with the songs they played.

## What a listener sees

The DJs log every song as it goes on air. For each song the provider shows the title, artist and
album, the album art the playlist links to (or a gold record when it links none), and a
description: the show and its hosts, whether the song is a live performance, a listener request
or by a local artist, and the notes the DJ wrote about it. A player without an album line shows
the first line of the description, the show, in its place.

Between songs the DJ talks. The playlist logs those air breaks without a song, and the provider
shows the show instead: the program as title, the hosts as artist, and the host's picture. A
song logged more than 20 minutes ago is no longer taken for what plays, and the show is shown
then too. Without any of it the player shows the station.

## The song's recording

KEXP links most songs to their MusicBrainz recording. The provider names that recording as the
song's uri in the now-playing data (`external://track/musicbrainz_recordingid:<id>`): the
recording itself, rather than an artist and title that other recordings share. A song KEXP links
to no recording names none.

## Timing

A play's airdate is when it went on air in the studio. The listener hears it after the
stream's own delay and the buffers of the server and the player, about 5 seconds by ear on a
Sonos speaker (`STREAM_DELAY`). The provider asks for the latest five plays and shows the latest
one that is at least that old. A play the DJ already logged but the listener doesn't hear yet
sets the next update for the moment it is due.

The stream also names each song in its ICY titles, once the DJ logs it and without art or
album, and names the host and the program ("Troy Nelson - Variety Mix") during an air break.
The provider opts into the in-band title handoff of the streams controller, so those titles are
never shown as they are: one waits until playback reaches it and then asks the provider for an
update. A play the title names is heard for sure by then, so when the playlist's clock is
behind, the provider shows that play from then on. A title that names no listed song, after
the song the stream named before, is the DJ talking when the DJ logged an air break since. A
title never takes the display back to an older play. A title the latest plays don't list asks
for them again, every 10 seconds for half a minute, since the DJ may log a song a little after
the stream names it; after that it is left to the regular update.

The stream may start with a message of its own, up to 30 seconds, before the live audio. It
joins the live audio where it is then, so the delay stays the same.

## Podcasts

KEXP publishes its podcasts on Omny. One request to Omny's programs service
(`https://api.omny.fm/orgs/<KEXP>/programs`) lists them all with the feed of each, and the
provider shows them by name, leaving out the ones Omny marks hidden or archived. A podcast's feed
is read when it is opened, through the shared podcast helpers, and its episodes and their audio
come from that feed. A search for KEXP finds every podcast, since they are all KEXP's; any other
search finds a podcast when every word of it is in the podcast's name or description.

## Past shows

KEXP keeps the stream of the last two weeks in an archive, the one behind "listen to past shows"
on kexp.org. The Past shows folder lists the programs that aired in the last 13 days, a day less
than the archive keeps, so the oldest show listed is still in it. Each program is a podcast, and
each show an episode, named by the day and the half hour it aired in Seattle and by its hosts. A
search finds a program by its name, its hosts or its genres. One request to the shows service
(`/v2/shows/`) lists all the shows of that time; a show ends when the next one starts, so the
show on air is not listed until it ended.

The archive (`/get_streaming_url/`) names the file that holds a moment of the stream and how far
into it that moment is. Its files are MP3 at a constant 128 kbit/s, cut per block of the
schedule, each starting ten minutes before its block and ending as the block ends. For a moment
two files hold, the archive names the later one. A show that runs past its block ends in the
next file, so the provider asks for the file that holds the show's end first, and then for the
file that holds the moment before that one starts, until it has the file that holds the show's
start. A show plays each file until the next one starts.

The audio streams through the provider (a custom stream), which asks the archive for the bytes of
each stretch with a range request, from where the listener seeks to. A dropped connection is asked
for again from the byte it stopped at. The archive's address stays on the server.

While a show plays, the provider shows the song played at that point of the show, from the show's
plays (`/v2/plays/?show_ids=`), which one request holds, and a second one at most. It sets the
next update for the moment the next song started, so the display switches right then, and
otherwise updates every 5 seconds, so a seek shows its song soon; those updates ask KEXP nothing.
The progress stays the listener's in the show, which they can seek in, rather than in the song.

## Requests

The station asks KEXP's playlist service for the latest plays when the stream names a new title,
which it does when the DJ logs a song or the DJ talks, and otherwise once a minute, which catches
what changes without a new title, such as the DJ's notes on a song. The plays asked for last are
taken as they are for 50 seconds, and every player on the station shares them; only a title they
don't list asks for them sooner, and never within 5 seconds of the last request. A show is asked
for once and kept for six hours.

What changes slowly is kept in Music Assistant's cache, so it also outlasts a restart: the list
of podcasts for a day, a podcast's feed for six hours, and the list of past shows for ten minutes.
Once those expire, the older list is still shown at once while it is asked for again. A past
show's plays, and the archive's answers about its files, are kept for two weeks, as long as the
archive keeps the show, since neither changes once the show ended. An archive answer that names
no file is not kept.

KEXP's API and Omny each have a throttler of their own, at one request a second. A request that
fails or times out is tried once more, about 5 seconds later. A service that asks to wait
gets no request from any player until the wait is over: a wait of up to a minute is sat out
once before the request is tried again, and a longer one fails the request. A call that comes
up during such a wait fails at once rather than waiting, and what is on display, or a list
asked for before, stands in. So when the playlist service does not answer, the plays asked for
before carry the display on, and when Omny does not, the podcasts listed before stay, and so do
the past shows.

The audio of a past show is asked for once per stretch of a file. A connection that drops is
asked for again from the byte it stopped at; one that drops without bringing anything is asked
for again after 1, 2 and 4 seconds, and playback stops after that.

## Logo

The provider icons (`icon.svg`, `icon_monochrome.svg`) redraw the four bars of the KEXP logo.
The station image is loaded from kexp.org and is not part of this repository. The logo and the
name belong to KEXP; Music Assistant is not connected with the station.

The gold record (`media/no_artwork.jpg`) was drawn for this provider. It reaches players through
the image proxy, which asks the provider for it by its path.
