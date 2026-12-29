#!/usr/bin/env bash
# Run at build time only. Fetch MVS's published result sheets directly from
# its own asset bucket. Keep only the headshots in the deployment image.
set -euo pipefail
cd "$(dirname "$0")"
if [[ -d .success-v2 ]]; then exit 0; fi
printf '%s  %s\n' 07caf5ad58eb438fc72eb75570c295880f9f518b48d7e06cd21609d9992aa362 success_seed.json | sha256sum -c --status
temp="$(mktemp -d ./.stories.XXXXXXXX)"
trap 'rm -rf -- "$temp"' EXIT
mkdir "$temp/out"
export MAGICK_THREAD_LIMIT=1
tool=magick
if ! command -v magick >/dev/null; then tool=convert; fi

sheet() {
    curl -fsS --retry 2 --retry-max-time 32 --connect-timeout 8 --max-time 18 \
        --max-filesize 1048576 -o "$temp/sheet.webp" \
        "https://mvsassets.s3.ap-south-1.amazonaws.com/uploads/$2"
    printf '%s  %s\n' "$1" "$temp/sheet.webp" | sha256sum -c --status
    "$tool" "$temp/sheet.webp" "$temp/sheet.miff"
}

# The numeric keys refer to the original seed order. The seed and each
# source sheet are checksum-locked so a changed sheet can never swap faces.
portrait() {
    "$tool" "$temp/sheet.miff" -crop "$2" +repage -strip \
        -sampling-factor 4:4:4 -quality 97 "$temp/out/$1.jpg"
}
# Sheet 1
sheet 4a0083156e086c209e3e519ad43f82ef5f264c0563e52447f926d371d2d5e289 '2026/june/class-12th-lakshya-banner-topper-april-result-2026-jpg.webp'
portrait 1 177x194+254+258
portrait 2 169x198+642+256
portrait 6 178x196+1036+258
portrait 7 163x198+1782+269
portrait 9 172x203+1410+258
portrait 10 174x198+258+690
portrait 15 169x203+646+690
portrait 16 176x198+1027+690
portrait 17 163x205+1415+690
portrait 19 160x205+1780+690

# Sheet 2
sheet adc4dacfa543cca96d3ea40ed1fa54cb08c14807af398a857597f8f439b166ba '2026/june/class-12th-lakshya-banner-topper-april-result-2026-page-3jpg.webp'
portrait 27 179x194+247+252
portrait 30 164x192+637+258
portrait 31 159x190+1029+267
portrait 32 161x194+1384+261
portrait 33 144x190+1785+274
portrait 36 162x194+248+672
portrait 37 159x190+639+674
portrait 38 161x198+1029+670
portrait 39 151x202+1393+674
portrait 40 172x192+1759+674

# Sheet 3
sheet aa63cd679bdbed80a48877ba8cd294f05af154b81f1f2d7b2ceab5a3d9c83189 '2026/june/class-12th-lakshya-banner-topper-april-result-2026-page-2jpg.webp'
portrait 21 156x212+263+243
portrait 22 167x200+655+243
portrait 23 176x198+1034+243
portrait 24 163x203+1426+243
portrait 41 167x200+1827+245
portrait 42 165x200+1410+673
portrait 43 167x198+1816+675
portrait 47 169x200+635+666
portrait 49 167x200+1012+670

# Sheet 4
sheet f2890cf97bd35fa7c9d9a59cea7087382848b2959be8ab4a1d788f26554b5d04 '2026/june/class-10th-udaan-banner-topper-april-result-2026-1jpg.webp'
portrait 11 165x198+229+243
portrait 12 165x200+615+241
portrait 28 165x200+1009+238
portrait 34 167x198+1408+238
portrait 35 165x205+1805+243
portrait 44 165x207+461+659
portrait 50 165x203+831+657
portrait 51 167x205+1228+657
portrait 52 172x198+1611+650

# Sheet 5
sheet b953605df9e6d3db4aedd7d576aead334c44aa8307ea0007f7b04e892ecab119 '2026/february/mvs-topper-2jpg-3.webp'
portrait 3 205x238+100+298
portrait 25 210x238+715+295
portrait 45 208x235+1343+303
portrait 46 205x235+103+658
portrait 48 210x238+715+655
portrait 53 205x238+1353+660

# Sheet 6
sheet 884545e1484c79590c8646b9d38c54343c6417d84b4726675396c573de4a49a5 '2025/february/mvs-home-banner-1.webp'
portrait 4 160x243+122+255
portrait 5 174x293+542+249
portrait 8 162x264+992+258
portrait 13 160x266+1427+258
portrait 14 151x246+1880+255
portrait 18 160x264+122+675
portrait 20 154x255+551+678
portrait 26 186x298+969+669
portrait 29 162x287+1448+684
portrait 54 168x290+1874+686

for i in {1..54}; do test -s "$temp/out/$i.jpg"; done
mv "$temp/out" .success-v2
echo "Success stories: prepared 54 original portraits."
