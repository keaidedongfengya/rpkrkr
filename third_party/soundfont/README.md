# FluidR3Mono GM SoundFont

`FluidR3Mono_GM2.SF2.zip` contains the unmodified, editable SoundFont
`FluidR3Mono_GM2.SF2` from Michael Cowgill's release of FluidR3Mono GM 2.312.
Extract the ZIP and open the SF2 in a SoundFont editor. The author's license
and changelog are included alongside the archive.

- [SF2 upstream revision](https://github.com/garpin7/FluidR3Mono_GM/tree/8de8b7a88267244870848e6892c9edcbf044c82b)
- [SF3 shipped by MuseScore 2.3.2](https://github.com/musescore/MuseScore/blob/45924076871483cb96b859cc374c5fbdbf76ba53/share/sound/FluidR3Mono_GM.sf3)

rpkrkr uses the upstream compressed SF3 at
`rpkrkr/assets/FluidR3Mono_GM.sf3`. Both banks identify themselves internally
as `FluidR3Mono_GM2-312.SF2`. The upstream notice releases the complete
SoundFont under the MIT License. The SF2's original metadata, including its
notice about redistributing samples, is preserved.

## SHA-256 checksums

```text
a54a4b9bdc7401a3a7ae153450f7f39fab2f8bb8c9102c68e9052860dfe466d3  FluidR3Mono_GM2.SF2
cfcd66d89e8386823400eca64934b14fbea7bf48ba1f00d21189af1262794ec2  FluidR3Mono_GM.sf3
```

## Converting an edited bank

[MuseScore's sf3convert](https://github.com/musescore/sftools/tree/3bcf19183102e9d30c3d84ff1ecb608d31d1369c)
can convert an edited SF2 to SF3. It is a separate build tool and is not
required at runtime.

```sh
sf3convert -z FluidR3Mono_GM2.SF2 FluidR3Mono_GM.sf3
```

The command produces a usable SF3. The tool and encoder versions and
settings can affect the output. The command does not establish a
byte-for-byte rebuild of the bundled MuseScore SF3.
