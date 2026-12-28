# Changelog

All notable changes to this project are documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Entries are generated from Conventional Commits by [git-cliff](https://git-cliff.org).

## [0.2.0] - 2026-12-28

### Added

- Use Static's star as the integration's icon (#109) ([2cecc6e](https://github.com/jimbottle/static-homeassistant/commit/2cecc6eb683961d34c34f9ea701fef891d7d3188))
- Name the integration Static Radio (#110) ([bd400a8](https://github.com/jimbottle/static-homeassistant/commit/bd400a8fd2a2ae986d1714311532191800450618))

[0.2.0]: https://github.com/jimbottle/static-homeassistant/compare/v0.1.0...v0.2.0
## [0.1.0] - 2026-12-28

### Added

- **timeline:** Add the timeline, MP3 seek and API client core (#3) ([24e657c](https://github.com/jimbottle/static-homeassistant/commit/24e657c54eb9e2f8c7a1b0cdd972f4c090afea1f))
- **tuner:** Add the integration skeleton, with no audio (#6) ([1acfb98](https://github.com/jimbottle/static-homeassistant/commit/1acfb98021e932c39d81b0cb3fb8346c7882efb5))
- **sensor:** Find a show's Support link, with the feed fallback (#7) ([a6ec1f7](https://github.com/jimbottle/static-homeassistant/commit/a6ec1f73600a931b38bfa3591b0f95473b677425))
- **sensor:** Add now-playing sensors and a safe feed request (#9) ([8b2a179](https://github.com/jimbottle/static-homeassistant/commit/8b2a1795c4ec7bd3a5b64b7773caa7d74faa5fa0))
- **sensor:** Add a listeners sensor per station, off by default (#11) ([662ebc4](https://github.com/jimbottle/static-homeassistant/commit/662ebc4cd5ffdda5192267ced779671905b3ad8e))
- **tuner:** Raise a repair notice when the schedule's format changes (#12) ([c06bbac](https://github.com/jimbottle/static-homeassistant/commit/c06bbac969abde7183f6854763f62227ffdb35ce))
- **tuner:** List the stations in the media browser (#14) ([be20953](https://github.com/jimbottle/static-homeassistant/commit/be20953d098831e12b4c395d635099b00dfbd021))
- **voice:** Add the English sentence pack with offline tests (#15) ([f57a180](https://github.com/jimbottle/static-homeassistant/commit/f57a180fe79591b53c86b1e6570917534b53bf7d))
- **voice:** Give the Support link by voice and media browser (#19) ([75cb103](https://github.com/jimbottle/static-homeassistant/commit/75cb103c10c67767d1d848e952535e45f26701ad))
- **tuner:** Add options, station selector and link by phone (#20) ([358b3c2](https://github.com/jimbottle/static-homeassistant/commit/358b3c202090fb00388cb316b0e66592fb49381f))
- **stream:** Play each station live on a tuned speaker (#23) ([60c758e](https://github.com/jimbottle/static-homeassistant/commit/60c758e3078e625a7ce0dcaaf24d47f1195b2432))
- Give the integration its own pixel-font icon (#31) ([3397f61](https://github.com/jimbottle/static-homeassistant/commit/3397f61578ba307db24e53cc959e4f374db37d89))
- **dial:** Add the ESPHome dial overlay on stock Voice PE 26.9.0 (#30) ([8593cd9](https://github.com/jimbottle/static-homeassistant/commit/8593cd9e42d931be3c7751656d712774e4513e93))
- **api:** Log each outgoing request when asked (#40) ([d416442](https://github.com/jimbottle/static-homeassistant/commit/d41644267c91cae3a84f6b0da1edf6f6b086dd50))
- **voice:** Match the phrasings and spellings heard at the speaker (#43) ([6ad892c](https://github.com/jimbottle/static-homeassistant/commit/6ad892c68c1b16f78ea7901b00266e876d829d11))
- **dial:** Tune with the volume dial on stock firmware after a double press (#44) ([7097ff1](https://github.com/jimbottle/static-homeassistant/commit/7097ff154a5f2b956e411c10cd9f1adbff7d58bf))
- **dial:** Say each station at once and load the one stopped on (#46) ([10bb850](https://github.com/jimbottle/static-homeassistant/commit/10bb8505a9aafe1935cad4081c3b1699e95e78d9))
- **dial:** Tune by the custom firmware's dial and light its station (#49) ([9a91996](https://github.com/jimbottle/static-homeassistant/commit/9a91996e84a39216ecd574bbac8d5625936ceae0))
- **dial:** Show the volume on the ring for a held turn (#51) ([65a2e81](https://github.com/jimbottle/static-homeassistant/commit/65a2e811041ecaca32f08cb5c416ec1466382bf0))
- **tuner:** Make the dial a circle, as Static's own is (#52) ([34b8f8f](https://github.com/jimbottle/static-homeassistant/commit/34b8f8fbbd9386020735b9b4f6e0b7fe4f8f8a59))
- **firmware:** Dial overlay on the Voice PE 26.11.0 beta (#69) ([a8f11cc](https://github.com/jimbottle/static-homeassistant/commit/a8f11ccbffd5f37c4ce41145e1eb01cd0bd964f1))

### Fixed

- **api:** Keep the schedule in hand when a new file cannot be used (#8) ([fb37d04](https://github.com/jimbottle/static-homeassistant/commit/fb37d04714ef1511a1cff9a35fc994088c5a1df2))
- **stream:** Never run more than a minute past the clock (#24) ([e625e29](https://github.com/jimbottle/static-homeassistant/commit/e625e29ed2f9e4a2f5e248c3b318bf0601790393))
- **stream:** Keep retrying an episode the host cuts after progress (#32) ([25f53d5](https://github.com/jimbottle/static-homeassistant/commit/25f53d55836363561e0fc834122cda13a955b8c8))
- **stream:** Ask a signed redirect exactly as the host wrote it (#34) ([3c44070](https://github.com/jimbottle/static-homeassistant/commit/3c44070abe9bdc80259f6f0ba3aaa4e139e94aa9))
- **voice:** Drop "play static on the speaker" from the sentence pack (#26) ([658bd22](https://github.com/jimbottle/static-homeassistant/commit/658bd22458df7acec8d479391282fda98479038c))
- **sensor:** Ask a feed's signed redirect exactly as written (#41) ([350a987](https://github.com/jimbottle/static-homeassistant/commit/350a9873fe26c8240960ac9ca345e1ead518e1e5))
- **stream:** Keep signed addresses out of a host-error warning (#42) ([649be74](https://github.com/jimbottle/static-homeassistant/commit/649be74ffd4d61d380d3643e42e12ca1c02ed6a8))
- **dial:** Keep the dial's place and the volume through a slow browse (#47) ([d6888f4](https://github.com/jimbottle/static-homeassistant/commit/d6888f495059f048a880cda6075009dd7a45be10))
- **dial:** Say the station again on a click against an end of the dial (#48) ([5cc9945](https://github.com/jimbottle/static-homeassistant/commit/5cc99453b80545c95e4c0c651518594ff0eb59f4))
- **dial:** Show the station on a flashed device at load (#50) ([988df4e](https://github.com/jimbottle/static-homeassistant/commit/988df4e31a387ac58c3d9c622c3210f0ddeb1275))
- **stream:** Refuse a listen through Home Assistant Cloud (#54) ([2de6751](https://github.com/jimbottle/static-homeassistant/commit/2de675194fa192c3506d463713c492a45b4b4906))
- **dial:** Load one station at a time, none a turn has left (#55) ([353c65f](https://github.com/jimbottle/static-homeassistant/commit/353c65f01f593f40e81e33c0ae759af6122c3031))
- **tuner:** Refuse a speaker that is out of reach, do not call it tuned (#60) ([4c274b7](https://github.com/jimbottle/static-homeassistant/commit/4c274b7c678a07dcc1c21711e9c3b680c2046445))
- **stream:** Take a file for an MP3 only on three frames in a row (#57) ([9d35b7c](https://github.com/jimbottle/static-homeassistant/commit/9d35b7c80861518529ccebfe2f79da0bf8f8457c))
- **stream:** Fail the episode, not the stream, on an odd address (#59) ([4395a7c](https://github.com/jimbottle/static-homeassistant/commit/4395a7c7e581f83144971e9107aa275a311160fb))
- **stream:** Let ffmpeg open audio files only, never a playlist (#58) ([6919657](https://github.com/jimbottle/static-homeassistant/commit/6919657c99a1f5dd1c75c48df212884e878c9943))
- **voice:** List every station, hear Sheila, order the dial as the app (#65) ([63168a8](https://github.com/jimbottle/static-homeassistant/commit/63168a8cf8d6c89a2af77d8a2928d82ecca14d48))
- **stream:** Retry cut episodes and keep the day's schedule playing (#66) ([2188dbd](https://github.com/jimbottle/static-homeassistant/commit/2188dbd13f046e6df4bd95f374992b9b5084eb9b))
- **tuner:** Keep on-air state through reloads, fix dial and voice (#67) ([0e08492](https://github.com/jimbottle/static-homeassistant/commit/0e08492109eea500f3b5f795e72031e4c546bd69))
- **dial:** A held turn is not taken for a press of the button (#71) ([f839199](https://github.com/jimbottle/static-homeassistant/commit/f839199b711fcc486e0eeed454ebda126238ad27))
- **dial:** Find the custom firmware by either form of ESPHome id (#77) ([242a675](https://github.com/jimbottle/static-homeassistant/commit/242a6754eda7edc719d32f970b0b5f2a0286586f))
- **stream:** Join an MP3 with an unreadable header by its size (#79) ([03e39f4](https://github.com/jimbottle/static-homeassistant/commit/03e39f4742f17f85e6ecaa515427d6afb73cbeef))
- **tuner:** Take only a station's own stream for Static (#81) ([10063be](https://github.com/jimbottle/static-homeassistant/commit/10063beba84b93c543e5515351354781a8bd4d2f))
- **dial:** Play the station the dial comes back to when silent (#82) ([ec3457b](https://github.com/jimbottle/static-homeassistant/commit/ec3457b7474de7896c84ecd20ea7f7f314ffdf2e))
- **tuner:** Keep a speaker's station by its id, not its name (#83) ([9f3bed8](https://github.com/jimbottle/static-homeassistant/commit/9f3bed8d7ce55156a89de0081743e2b36c2d973f))
- **voice:** Keep a reply to one sentence for more real titles (#84) ([6ede23f](https://github.com/jimbottle/static-homeassistant/commit/6ede23fd18467c3fb1f0cf3e9b65956822d41281))
- **stream:** End the ffmpeg that reads a station's name aloud (#85) ([2a85996](https://github.com/jimbottle/static-homeassistant/commit/2a85996eb1e0c780838db6576d710a885a3e964c))
- **stream:** Rejoin live where an episode ends, sparing bulletins (#86) ([823396b](https://github.com/jimbottle/static-homeassistant/commit/823396b7a11738f8b50016cc400c7bde78cba018))
- **stream:** Let a look at a station leave the one playing alone (#88) ([fd63942](https://github.com/jimbottle/static-homeassistant/commit/fd63942e4ef70f5b70539f52046c9e79518bd319))
- **docs:** Keep a title's own address from becoming a card link (#87) ([50c7cf6](https://github.com/jimbottle/static-homeassistant/commit/50c7cf66093db7289440df976fccad62263da47f))
- **tuner:** Keep the station asked for last when two tunes overlap (#94) ([02ccb43](https://github.com/jimbottle/static-homeassistant/commit/02ccb4317368cdacce5e29c9a966392bf0dc8758))
- **stream:** Keep a part sample in place when silence stands in (#99) ([b2aa1ce](https://github.com/jimbottle/static-homeassistant/commit/b2aa1ceade2c1577c35d5c3d92ada4489ce1dbe3))
- **dial:** Switch the firmware dial off when it stops being watched (#96) ([48766dc](https://github.com/jimbottle/static-homeassistant/commit/48766dce325e282f0b660d138f7c81c5bbd0f165))
- **dial:** Keep a volume set by voice from being read as dial clicks (#98) ([fe86462](https://github.com/jimbottle/static-homeassistant/commit/fe86462a37168c0d89c3506d161278c4b79bc09b))
- **dial:** Follow the selector and firmware entities after a rename (#97) ([1b2765a](https://github.com/jimbottle/static-homeassistant/commit/1b2765a75772612e3bf64bb20f5a9ce7614b0b2a))
- **stream:** Catch up a late stream mid-episode as Static's players do (#101) ([59c1f01](https://github.com/jimbottle/static-homeassistant/commit/59c1f01f5354822afec828b8d8095f65dbd56beb))
- **voice:** Match the recognizer's "she will" spellings of SHEILA B (#102) ([4c31df4](https://github.com/jimbottle/static-homeassistant/commit/4c31df43f6ab76123787784cc6f5d5a3522c4c52))
- **tuner:** Tune a speaker back to live when it plays on from a pause (#104) ([ca8bc01](https://github.com/jimbottle/static-homeassistant/commit/ca8bc01e3e29600f5d4c637d34bd9d26794078be))
- **tuner:** Tune a speaker with no title back to live after a pause (#105) ([72e2c20](https://github.com/jimbottle/static-homeassistant/commit/72e2c20b131be9358312b5ece961d62d45f5f4d3))
- **tuner:** Keep a speaker with no title on Static after it reconnects (#106) ([e6ff62b](https://github.com/jimbottle/static-homeassistant/commit/e6ff62bfc85116b90080db2b89bdd285d36ef492))

[0.1.0]: https://github.com/jimbottle/static-homeassistant/releases/tag/v0.1.0
