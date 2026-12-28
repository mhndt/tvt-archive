# Protocol notes

Notes on the archive protocol observed on a TVT TD-C12. Archive sessions use TCP port 9008. Multi-byte integers are little-endian unless noted.

## Framing

The camera begins each connection with a 64-byte greeting. The first four bytes are ASCII `head`; bytes 28-31 contain the key used for login.

Application objects use:

```text
4 bytes  ASCII "1111"
4 bytes  payload length
N bytes  payload
```

A zero payload length is a heartbeat.

A payload length of `0xFFFFFFFF` marks a fragmented object. The outer header is followed by six 32-bit fields:

```text
object ID
chunk count
total object length
chunk index
chunk length
reserved
```

Chunk indexes are 1-based. The reserved field is zero on the TD-C12. Chunks are grouped by object ID and reassembled in index order.

## Message header

Each application payload begins with:

```text
uint32 kind
uint32 request ID
uint32 target
uint32 body length
body
```

Archive requests use target `3`.

| Operation | Request | Response |
|---|---:|---:|
| Login | `0x00000101` | `0x01000101` |
| Recording metadata | `0x00000411` | `0x0100040F` |
| Start playback | `0x0000090B` | `0x01000909` |
| Continue playback | `0x0000090A` | — |
| Suspend playback | `0x00000907` | — |
| Resume playback | `0x00000906` | — |
| Stop playback | `0x00000908` | — |
| Recorded media | — | `0x01000C05` |

## Login

The login request uses request ID `0x00000105` and a 116-byte body.

```text
+0x04  username and terminating NUL, XOR transformed
+0x24  32-byte password field, zero-padded then XOR transformed
+0x68  6-byte client tag
+0x70  uint32 3
```

The username and password are XORed with the four-byte key from the greeting, repeated across the field.

After login, a zero-length outer frame is sent every four seconds as a heartbeat.

## Recording metadata

Metadata requests use request ID `0x0000FFFF`.

The body begins with a 64-byte NUL-padded ASCII command name.

### Capabilities

`GetRecordType` lists the recording types the camera supports, as `item` elements.

`GetAlarmStatus` returns `recStatusInfo` (`true` while recording) and lists `SdCard` only when the card is usable. It does not touch the card.

`GetSdCardStatus` returns `status` (`normal`, `no card`, `unformat`, `formatting`, `format fail`, and others) with `totalSize` and `usedSize` in MB. On firmware 4.2.1, reading the free space while the recorder opens its next file can deadlock the recorder and the command worker: recording stops and logins go unanswered until the camera restarts. The bridge sends it only when nothing is recording.

Some firmware returns unquoted attribute values in these replies, such as `count=6`, so they are not always well-formed XML.

### Recording dates

`SearchRecordDate` returns dates containing recordings. Dates are represented as `YYYY-MM-DD`.

### Recording ranges

`SearchByTime` appends an XML request containing `starttime`, `endtime`, and the recording types to include, normally those from `GetRecordType`:

```text
manual
nic broken
schedule
motion
sensor
intel detection
```

Returned recording items contain:

```text
text       local start time, YYYY-MM-DD HH:MM:SS
seconds    duration
recType    recording type
```

Responses may contain an HTTP-like prefix before the XML document.

## Playback

Playback starts with `0x0000090B`. The request body is 32 bytes:

```text
+0x00  uint32  0x00145000
+0x04  byte    1
+0x05  byte    backup: 1 for exports
+0x06  byte    0
+0x07  byte    0
+0x08  uint32  1
+0x0C  uint64  start epoch
+0x14  uint64  end epoch
+0x1C  uint32  0
```

The start and end epochs are derived from camera-local timestamps.

A successful request is acknowledged with `0x01000909`. NVMS ignores the acknowledgement body. Recorded media then arrives as `0x01000C05` using the playback request ID.

## Recorded media

Media messages have a 40-byte header followed by the declared payload.

```text
+0x00  4-byte marker
+0x08  uint32 width
+0x0C  uint32 height
+0x10  uint64 timestamp, microseconds
+0x20  uint32 payload length
+0x28  payload
```

### Video

Video is H.264 Annex B. Payloads begin with a three- or four-byte Annex B start code.

Marker `00 00 00 01` denotes a keyframe.

### Audio

Audio uses marker:

```text
01 22 00 01
```

The payload begins with a four-byte native prefix followed by mono 8 kHz G.711 A-law samples.

The TD-C12 normally returns 320 bytes of A-law audio per media message, about 40 ms.

## Flow control

Recorded media is delivered in bags of 100 video frames with interleaved audio.

A bag-end message has its first two body bytes set to zero and body byte 3 set to `2`. The next bag is requested with `0x0000090A`, using the active playback request ID and an empty body.

A message with its first two body bytes set to zero and body byte 3 set to `3` marks the end of the recording.

NVMS also sends `0x00000907` with request ID `0` and an empty body when its player falls more than 80 frames behind, then `0x0000090A` once it catches up.

## Seeking

NVMS runs one playback per connection. To seek it sends `0x00000908` with request ID `0` and an empty body, then another `0x0000090B` with a new request ID and start time. Media for the old request ID is discarded.


## DVR (TCP 6036)

Older TVT DVRs use the same framing with a separate command set. Sources: DVR firmware 3.4.5, cross-checked against NVMS Lite 2.1.4 `NetDeviceDVR.dll` and the TVT Linux SDK (`CDVRNetDevice_V3`).

Differences from TCP 9008:

```text
third header word   1 (NVMS) or 4 (SDK) instead of 3
fragments           "1111", length, "PACK", six uint32 chunk fields, chunk
```

| Operation | Request | Reply |
|---|---:|---:|
| Login | `0x00000101` | `0x00010001`, `0x00010002` |
| Logout | `0x00000102` | — |
| Live start, change, stop | `0x00000201`, `0x00000202`, `0x00000203` | — |
| Key frame | `0x00000204` | — |
| Search | `0x00000501` | `0x00050001`, `0x00050002` |
| Playback | `0x00000502` | — |
| Pause, play, fast forward, rewind | `0x00000503`, `0x00000504`, `0x00000505`, `0x00000506` | — |
| Stop playback | `0x00000507` | — |
| Lock, unlock, delete recordings | `0x00000508`, `0x00000509`, `0x0000050A` | — |
| Playback acknowledgement | `0x0000050B` | — |
| Start result | `0x0000050C` | `0x00050003` |
| Media | — | `0x0A000001` |
| Alarm and record status | — | `0x09000001`–`0x09000008` |

### Login

120-byte body, credentials in plain text:

```text
+0x00  uint32  connect type, 5 (NVMS) or 1 (SDK)
+0x08  username, up to 35 bytes
+0x2C  password, up to 35 bytes
+0x50  host name
+0x6C  6-byte MAC
+0x74  uint32  4
```

The 348-byte reply holds the channel count at `+0x50` (uint16), the device name at `+0x8C`, and firmware at `+0xB0`. A failed reply holds the same codes as TCP 9008.

### Search and playback

44-byte body:

```text
+0x00  uint32  mode: 0 dates, 1 times, 2 events; 1 for playback
+0x04  uint32  request ID; stream ID for playback commands
+0x08  uint64  channel mask
+0x10  uint64  channel mask
+0x18  uint32  start, Unix seconds
+0x1C  uint32  stop, Unix seconds
+0x20  uint32  frame index for the acknowledgement; otherwise 0
+0x24  uint32  record types: 1 manual, 2 schedule, 4 motion, 8 sensor
```

Event replies are 16 bytes followed by 24-byte entries; entry fields 2, 4, and 5 are the record type (low four bits), start, and stop. Date replies use 8-byte entries starting with day, month, and a uint16 year.

Playback stream IDs start at 10. `0x0000050C` after `0x00000502` or `0x00000201` returns `0x00050003`, whose first uint32 is 1000 when the stream started and 1002 when the DVR has no free streams. A user without playback rights for the channel still gets 1000, followed by no media.

Firmware 3.4.5 filters outgoing frames of channels above 32 by the bit of the next channel (`PUB_HasBit64` subtracts 31 instead of 32), so playback and live requests for those channels set both bits. Frames of the next channel are not sent but still count towards the acknowledgement window, so the bridge acknowledges further ahead while such a channel is silent. The last channel of a DVR with more than 32 channels cannot be streamed.

### Live

36-byte body: uint32 0, then uint64 masks for main stream, sub stream, an unused stream, and audio. Each request carries the complete set.

### Media

A 60-byte header precedes the payload:

```text
+0x00  uint32  key frame
+0x04  uint32  type: 1 video, 2 audio, 3 video format, 4 audio format (WAVEFORMATEX), 9 end
+0x08  uint32  payload length
+0x0C  uint32  width
+0x10  uint32  height
+0x18  uint32  channel
+0x20  uint32  frame index
+0x24  uint32  flags: 0x20 main stream, 0x40 sub stream
+0x28  uint32  stream: 0 live, else the playback stream ID
+0x2C  int64   time, microseconds since the epoch
```

Type 9 ends a playback and is matched by stream only; its channel is 0 when the range holds no footage. Audio payloads made of 324-byte blocks carry a 4-byte prefix before each 320 bytes of samples, as on TCP 9008.

The DVR stops sending 25 frames per channel past the last acknowledged frame index. The bridge acknowledges every 8 frames, and withholds the acknowledgement after 100 video frames until the player needs more, matching the TCP 9008 bags.

NVMS sends a heartbeat every 4 seconds on every device connection.
