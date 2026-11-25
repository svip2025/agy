#!/bin/bash
# Turn off X screensaver/blanking on every live display.
for sock in /tmp/.X11-unix/X*; do
  [ -e "$sock" ] || continue
  disp=":${sock##*X}"
  DISPLAY="$disp" xset s off 2>/dev/null || true
  DISPLAY="$disp" xset s noblank 2>/dev/null || true
  DISPLAY="$disp" xset -dpms 2>/dev/null || true
done
