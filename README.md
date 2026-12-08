# Client

Windows x64 build scripts for the BTW online client with Brutal Morrowind 0.4.4, OpenMW 0.52 RC2 and TES3MP.

The workflow builds the client and the native BTW module, tests the network protocol, and checks the installed executable and the Dark Messiah importer. It uses the read-only Actions secret `BTW_SOURCE_READ` for the private client and container SDK inputs. The build result is encrypted for its recipient before artifact upload.
