# Synthetic inbound media

The samples are a generated tone and two blue frames, each 250 ms in total.
The tests use the stored bytes, without a runtime FFmpeg dependency.
To regenerate in an empty directory with FFmpeg 9, run

```sh
ffmpeg -f lavfi -i sine=frequency=440:sample_rate=16000:duration=0.25 -fflags +bitexact -c:a libopus -application voip -b:a 12k voice.ogg
ffmpeg -f lavfi -i color=blue:size=32x32:rate=8:duration=0.25 -fflags +bitexact -c:v libx264 -profile:v baseline -threads 1 -bsf:v filter_units=remove_types=6 -movflags +faststart clip.mp4
for f in voice.ogg clip.mp4; do ffmpeg -v error -xerror -i "$f" -f framemd5 -; done
```
