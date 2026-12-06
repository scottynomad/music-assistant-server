# KEXP

Plays [KEXP 90.3 FM](https://www.kexp.org), the listener-powered station from Seattle, as a radio
station. The stream is KEXP's AAC stream at 160 kbit/s (44.1 kHz stereo). Its ICY titles name
each song, but carry no art, album or show, so what plays comes from the station's public
playlist service (`https://api.kexp.org/v2/`), the one behind the playlist on kexp.org.

The provider also lists the podcasts KEXP publishes, such as Live on KEXP and The Runcast, under
a Podcasts folder next to the station.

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
sets the next update for the moment it is due. Plays that are logged after the song starts catch
up within `STREAM_DELAY` seconds.

The stream also names each song in its ICY titles, once the DJ logs it and without art or
album, and names the host and the program ("Troy Nelson - Variety Mix") during an air break.
The provider opts into the in-band title handoff of the streams controller, so those titles are
never shown as they are: one waits until playback reaches it and then asks the provider for an
update. A play the title names is heard for sure by then, so when the playlist's clock is
behind, the provider shows that play from then on. A title that names no listed song, after
the song the stream named before, is the DJ talking when the DJ logged an air break since. A
title never takes the display back to an older play.

The stream may start with a message of its own, up to 30 seconds, before the live audio. It
joins the live audio where it is then, so the delay stays the same.

## Podcasts

KEXP publishes its podcasts on Omny. One request to Omny's programs service
(`https://api.omny.fm/orgs/<KEXP>/programs`) lists them all with the feed of each, and the
provider shows them by name, leaving out the ones Omny marks hidden or archived. A podcast's feed
is read when it is opened, through the shared podcast helpers, and its episodes and their audio
come from that feed. A search for KEXP finds every podcast, since they are all KEXP's; any other
search finds a podcast when every word of it is in the podcast's name or description.

## Requests

Every playing stream asks for updates every 5 seconds. Answers are kept for five seconds, so
players on the station share one request, and a show is asked for only once, when its first
play comes up. The list of podcasts is kept for a day, and a podcast's feed for six hours. All
requests to the playlist service and to Omny go through one throttler, and a rate-limited
answer pauses requests to that service for as long as it asks, or a minute. When the playlist
service does not answer, what is on display stays; when Omny does not, the podcasts listed
before stay.

## Logo

The provider icons (`icon.svg`, `icon_monochrome.svg`) redraw the four bars of the KEXP logo.
The station image is loaded from kexp.org and is not part of this repository. The logo and the
name belong to KEXP; Music Assistant is not connected with the station.

The gold record (`media/no_artwork.jpg`) was drawn for this provider. It reaches players through
the image proxy, which asks the provider for it by its path.
