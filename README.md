# Internet Radio

Search internet radio stations from Radio Browser and play them on the eisy itself, out to a **Bluetooth speaker** or the eisy's **back earphone jack**. Work in progress, created with eisy-ai.

## Requirements
- **No other plugin is needed to play radio.** In particular, this plugin does **not** use the AudioPlayer plugin; it plays the streams itself with `ffmpeg`.
- **Back earphone jack:** nothing else is needed. The jack is the eisy's USB audio chip, found by name (default match `ATE1133`). This is the chip name on the eisy model 5226 it was tested on. If another eisy reports a different chip name, the back jack will not be found (the status shows *No Speaker Found*). To fix it, look at the `pcm` lines in `/dev/sndstat` (for example with `cat /dev/sndstat`), pick a word from the name of the USB audio chip (not the HDMI one), and enter it in the `JACK_NAME_MATCH` setting on the configuration page.
- **Bluetooth speaker:** this plugin does not pair or connect speakers itself. To play on Bluetooth, a speaker must **already be connected through the eisy's own Bluetooth setup** (the eisy's Bluetooth plugin), which makes the speaker available to the system as `/dev/dsp`. If you only use the back jack, you do not need the Bluetooth plugin at all.
- With the output set to **Auto**, the plugin uses the Bluetooth speaker when one is connected and the back jack otherwise, so it still works if no speaker is connected. If you force **Bluetooth** and no speaker is connected, the status shows *No Speaker Found*.
- Internet access is needed to search the station directory and to play the streams.

## What you get
- **Internet Radio** controller with a **Search Stations** button.
- **Radio Player** node with: Play, Stop, Next Station, Previous Station, **Select Station** (pick from the search results), **Play Favorite** (pick from your saved favorites), Set Volume, Set Output (Auto / Bluetooth / Back Jack), Save to Favorites, Remove from Favorites, **Move Favorite Up**, **Move Favorite Down**, Search Stations.
- Status on the node: Playback (Stopped / Playing / Starting / Error / No Speaker Found), **Station** (the station's number in the search results, or None), **Title** and **Artist** (the song now playing, when the station sends it - new in 1.2.0), **Favorite** (the station's slot in your favorites, or None), Stations in List (how many search results there are), Volume, Output, and **Search** (Idle / Searching / Done / No Results / Failed, with the outcome shown as text, for example "Found 25 stations for 'jazz'").
- All commands can be used in Programs.

## Song information (new in 1.2.0)
- While a station plays, the Radio Player node shows the current song on its **Title** and **Artist** lines, like the Now Playing node of the WiiM plugin.
- **How it works:** many stations (Icecast and Shoutcast servers) send the song name inside their audio stream. The player, `ffmpeg`, does not report it, so the plugin opens a brief **second connection** to the same station, asks for the song name, reads the first one and closes the connection again. It does this when playback starts and then about every 20 seconds (never more often than every 15 seconds). Each check reads roughly 8 to 45 KB of the stream.
- **Limits:**
  - The display can be up to about 20 seconds behind the music.
  - Stations send "Artist - Title" as one piece of text. The plugin splits it at the first " - ", so an artist whose name contains " - ", or a title in a different layout, can be split in the wrong place. If a text has no " - " it is shown as the Title only.
  - Some stations send no song name, only their own name, or nothing useful. Text that is just the station's name is ignored, and those stations show *None*. A station that puts a different name in front (for example a network name instead of the artist) will show that name as the Artist.
  - Stations that use HLS (playlist) streams do not offer this information, so they show *None*.
  - The second connection is extra traffic. A station's server may count it as another listener, or refuse it; if it is refused the lines simply stay *None* and playback is not affected.
  - The lines are cleared when you press Stop, when the station changes, when the status goes to Error or No Speaker Found, and when the plugin starts.
- **Turning it off:** set `SONG_INFO` to `no` on the configuration page. The plugin then makes no extra connections and the two lines stay *None*.
- Like the WiiM plugin, the text is written into the node's choices (so it appears on the page) and the choices are resent whenever the song changes. Characters that the screen would show wrongly are replaced: "&" becomes "and", and "<" and ">" become parentheses. You may need to refresh the page to see a change.

## Favorites (new in 1.1.0)
- You can keep **up to 10 favorites**. They have their own choices, separate from the search results: **Play Favorite** lists them as "1. Name", "2. Name" and so on, and the node's **Favorite** line shows which slot is playing.
- **Save to Favorites** saves the station that is selected or playing into the next free slot. It tells you if the station is already a favorite, or if all 10 slots are full (remove one first with **Remove from Favorites**).
- **Remove from Favorites** removes the selected or playing station from your favorites. The other favorites move up to close the gap.
- **Move Favorite Up** and **Move Favorite Down** move the selected or playing favorite one slot earlier or later. Choose it first with **Play Favorite** (or just play it), then move it. At the first or last slot, nothing moves and you get a short message. The order is remembered across restarts.
- **Select Station** lists only the search results. A station you saved stays in the results until the next search replaces them, and it stays in your favorites.
- **Play** with no station chosen yet starts favorite 1 (or search result 1 if you have no favorites). If a station is already remembered, Play replays it.
- **Next Station** and **Previous Station** step through the list the current station came from: your favorites if you are playing a favorite, otherwise the search results.
- If you used an earlier version that kept more than 10 favorites, only the first 10 are kept.
- Favorites survive new searches and plugin restarts. You may need to refresh the page to see the new choices after a change.

## How it works
- Stations come from the free [Radio Browser](https://www.radio-browser.info/) directory. Set `SEARCH_TEXT` (and optionally `SEARCH_BY`, `COUNTRY_CODE`, `MAX_RESULTS`) on the plugin's configuration page, then press **Search Stations**.
- **Seeing the stations found:** after every search, and whenever you change favorites, the plugin
  - shows the numbered list of search results as a banner on the plugin's configuration page (it stays until the list changes),
  - rewrites the node's choices so **Select Station** lists the search results by name, for example "3. 101 SMOOTH JAZZ", and **Play Favorite** lists your favorites by name, and
  - writes the lists to the plugin log.
  You may need to refresh the page to see the new names.
- A search that finds nothing does **not** erase your current list; it tells you the previous list was kept.
- **Search feedback:** while a search runs the node's Search line shows *Searching*; afterwards it shows how many stations were found, and says so when the list is the same as before. The same message appears as a banner on the configuration page and clears itself after a minute.
- Searching by name only matches words in the station's name (a call sign such as "wmgk" may not be in the directory at all). To find stations of a kind, use `SEARCH_BY` = `genre` with, for example, `classic rock`, optionally with a `COUNTRY_CODE`.
- Playback uses `ffmpeg` (MP3, AAC, HTTPS and HLS streams). Volume changes while playing without interrupting the stream.
- **Outputs:** **Bluetooth** uses the speaker connected through the eisy's Bluetooth setup (the system exposes it as `/dev/dsp`). **Back jack:** the eisy's USB audio chip is found by name in `/dev/sndstat` (default match `ATE1133`) because its device number can change. The HDMI/DisplayPort output is never used.
- If no speaker is available the status shows *No Speaker Found* and a message appears on the configuration page. The plugin resumes by itself when an output appears (it checks every 20 seconds); you do not need to press Play. A dropped stream is retried up to 3 times.
- After a plugin restart the volume, output and station are remembered, but playback does **not** start by itself - press Play.
- **No stray audio:** each stream has a small watchdog that stops ffmpeg if the plugin process disappears (restart, crash or kill), and on startup the plugin stops any ffmpeg left over from a previous run (its process id is kept in `persist/ffmpeg.pid`).
- **Click counter (since 1.0.4):** Radio Browser asks apps to report when a listener plays a station; it uses those reports to rank stations by popularity. When you start a station with Play, Next Station, Previous Station, Select Station or Play Favorite and it actually begins playing, the plugin tells Radio Browser, in the background, that the station was played. Only the station's id is sent (like any request, it also shows your internet address to the Radio Browser server). A retry after a dropped stream, an automatic resume, a volume or output change, or the same station again within a minute is not counted. A failure to report never affects playback. To turn this off, set `COUNT_CLICKS` to `no` on the configuration page.

## Notes and limits
- **Tested by hand** on an eisy (model 5226), up to version 1.0.5: station search by name and by genre with a country, the station list shown by name in Select Station, Play/Stop, Next/Previous, live volume changes, both the Bluetooth speaker and the USB-audio back jack, Save to / Remove from Favorites (a saved favorite was still there after a plugin restart), a plugin restart while playing (ffmpeg was stopped), unplugging the back jack while playing (the status changed to *No Speaker Found* with a message, and playback restarted by itself within about 30 seconds of the jack being plugged back in, with nothing pressed), the click report sent by the running plugin to Radio Browser, switching the Bluetooth speaker off and on while playing (see the next item), and the Search line and search banner on the pages.
- **New in 1.1.0 and tested by hand on the eisy:** Play Favorite (from the separate Favorites choices) and Move Favorite Up / Down.
- **New in 1.1.0 and not yet tested by hand:** the limit of 10 favorites, Play starting favorite 1 when nothing is chosen, and Save to / Remove from Favorites working on the new separate list. These are covered by automated tests only.
- **New in 1.2.0 and tested by hand on the eisy:** the Title and Artist lines on the Radio Player node showing the song of a playing station, in a live test with the `SONG_INFO` setting left at its default (`yes`).
- **New in 1.2.0 and not yet tested by hand:** turning `SONG_INFO` off, and most individual stations. A separate check of the code that reads the song name from a stream was run once from the eisy's shell against 14 stations from a saved list: all 14 answered within about 2 seconds; about 8 gave a real "Artist - Title", 4 gave only the station's own name, and 2 gave nothing. Results will differ from station to station (see the limits above). The rest of the song feature is covered by automated tests that use made-up stream data (including local fake Icecast and Shoutcast-style servers), not by a real run of the plugin.
- **Bluetooth speaker switched off or out of range:** the plugin cannot tell that the speaker is gone, because the system still offers the Bluetooth output. The status therefore keeps saying *Playing* (on Bluetooth) while the speaker is off, and the music comes back by itself when the speaker returns, with nothing pressed. Keep this in mind if a Program reacts to the Playback status: it cannot tell "playing" from "playing into a speaker that is off".
- **Not yet tested:** a hard kill of the plugin process (`kill -9`). The watchdog and the start-up cleanup that are meant to stop stray audio in that case are covered by automated tests, not yet by a real kill.
- If a Bluetooth speaker's link is dead while the system still exposes `/dev/dsp`, audio can stall; changing output or pressing Stop then Play recovers.
- Only plain `http://` and `https://` stream addresses are accepted.

## License Notice

This plugin's development referenced the following source(s), whose license is not on the standard permissive allowlist. Review their license terms before relying on or redistributing this plugin:

- [freebsd-src/sys/sys/procctl.h at master · freebsd/freebsd-src · GitHub](https://github.com/freebsd/freebsd-src/blob/master/sys/sys/procctl.h) -- license: NOASSERTION
- [GitHub - AnowHosting/radio-browser-api-documentation: 📻 Complete Radio Browser API Documentation for Developers](https://github.com/AnowHosting/radio-browser-api-documentation) -- license: NOASSERTION
- [GitHub - ju-git/icyfix: Clean a a downloaded shoutcast stream, and write metadata in a .cue file · GitHub](https://github.com/ju-git/icyfix) -- license: GPL-3.0

See LICENSE.md for full third-party attribution.
