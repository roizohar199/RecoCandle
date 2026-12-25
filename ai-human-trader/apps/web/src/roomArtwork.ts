// The chart and operators are live overlays. Scenery uses their 480 × 500 coordinate system.
const floor = `
  <pattern id="tile" width="40" height="32" patternUnits="userSpaceOnUse" x="0" y="14">
    <path fill="#10122d" d="M0 0h40v32H0z"/>
    <path fill="#191b40" d="M1 1h19v15H1zM21 17h19v15H21z"/>
    <path fill="#161939" d="M21 1h19v15H21zM1 17h19v15H1z"/>
    <path fill="#282954" d="M1 1h19v1H1zM21 1h19v1H21zM1 17h19v1H1zM21 17h19v1H21z"/>
    <path fill="#2f3260" d="M1 1h1v2H1zM21 1h1v2h-1zM1 17h1v2H1zM21 17h1v2h-1z"/>
  </pattern>
  <pattern id="louvers" width="4" height="3" patternUnits="userSpaceOnUse">
    <path fill="#090d26" d="M0 0h4v3H0z"/><path fill="#33345a" d="M0 0h2v3H0z"/>
  </pattern>
  <pattern id="keys" width="4" height="3" patternUnits="userSpaceOnUse">
    <path fill="#505784" d="M0 0h3v2H0z"/>
  </pattern>
  <pattern id="wall" width="32" height="20" patternUnits="userSpaceOnUse">
    <path fill="#10122d" d="M0 0h32v20H0z"/>
    <path fill="#1e2047" d="M1 1h31v19H1z"/>
    <path fill="#282951" d="M1 1h31v2H1z"/>
  </pattern>
  <linearGradient id="wallLight" x2="0" y2="1">
    <stop stop-color="#0a0c24"/><stop offset=".43" stop-color="#342362" stop-opacity=".1"/>
    <stop offset="1" stop-color="#0f0a2a" stop-opacity=".68"/>
  </linearGradient>
  <radialGradient id="violet">
    <stop stop-color="#8857ff" stop-opacity=".54"/><stop offset="1" stop-color="#5c35f0" stop-opacity="0"/>
  </radialGradient>
  <radialGradient id="blue">
    <stop stop-color="#3b9aff" stop-opacity=".48"/><stop offset="1" stop-color="#1961ed" stop-opacity="0"/>
  </radialGradient>
  <linearGradient id="glass" x2="0" y2="1">
    <stop stop-color="#1b2860"/><stop offset="1" stop-color="#0d1332"/>
  </linearGradient>
  <g id="aisle">
    <path fill="#0f122d" d="M-5 0H5v342H-5z"/>
    <path fill="#292455" d="M-4 0h2v342h-2zM2 0h2v342H2z"/>
    <path fill="#4b3784" d="M-1 0h2v342h-2z"/>
    ${[8, 80, 124, 196, 240, 312].map(y => `<g transform="translate(0 ${y})">
      <path fill="#6739ca" d="M-3 0h6v17h-6z"/>
      <path fill="#ba9aff" d="M-1 0h2v17h-2z"/>
      <path fill="#9171f9" d="M-1 20h2v3h-2z"/>
      <ellipse fill="url(#violet)" rx="14" ry="26" cy="9"/>
    </g>`).join('')}
  </g>
  <g id="edge">
    <path fill="#080a1e" d="M0 0H10v500H0z"/>
    <path fill="#292951" d="M2 0h5v490H2z"/>
    <path fill="#494575" d="M5 0h2v487H5z"/>
    ${[19, 105, 160, 276, 392].map(y => `<g transform="translate(0 ${y})">
      <path fill="#0b1030" d="M0 0h9v39H0z"/><path fill="#25449e" d="M2 3h5v33H2z"/>
      <path fill="#589dff" d="M4 4h2v31H4z"/><ellipse fill="url(#blue)" cx="5" cy="19" rx="17" ry="34"/>
    </g>`).join('')}
  </g>`;

const fixtures = `
  <g id="plant">
    <path fill="#070b21" d="M-19 -4h38v6h-38zM-13 -20h26v15h-3v6h-20v-6h-3z"/>
    <path fill="#33366b" d="M-10 -16h20v10H8v4H-8v-4h-2z"/>
    <path fill="#595894" d="M-10 -14h4v9h-2v-2h-2zM-6 -5h7v2h-7z"/>
    <path fill="#7576ad" d="M-11 -18h22v3h-22z"/>
    <path fill="#171b44" d="M-8 -20H8v3H-8z"/>
    <path fill="#126065" d="M-2 -17v-13h-2v-17h4v16h2v14zM0 -18v-9h8v-7h4v8H6v4H3v4z"/>
    <path fill="#123742" d="M-4 -27h-8v-4h-4v-4h-3v-9h9v4h5v6h4v7zM0 -30v-12h4v-5h5v-5h9v11h-3v6H9v5z
      M-4 -21h-11v-3h-5v-9h10v3h5v3h4v6zM3 -17v-7h3v-4h5v-4h9v9h-5v3H9v3zM-6 -36h-4v-9h-3v-9h8v4h5v11h-2v6h-4z"/>
    <path fill="#198978" d="M-4 -29h-5v-3h-5v-5h-3v-5h6v3h5v6h2zM-7 -39v-8h-4v-5h5v4h4v9z
      M3 -31v-10h4v-5h4v-4h5v8h-4v6H8v5zM-4 -22h-9v-4h-5v-5h6v3h5v2h3zM6 -20v-4h4v-4h3v-2h5v6h-5v3z"/>
    <path fill="#43c6a0" d="M-17 -42h6v3h-6zM-11 -39h3v4h-3zM-11 -52h5v4h-5zM-6 -48h3v4h-3z
      M7 -46h4v4H7zM11 -50h5v4h-5zM-18 -31h6v3h-6zM-12 -28h4v2h-4zM10 -28h4v3h-4zM14 -30h4v3h-4z"/>
    <path fill="#4f8bcf" d="M-3 -22v-10h4v-6h5v8H3v8z"/>
  </g>
  <g id="sideWall">
    <path fill="#0c1027" d="M14 15h69v111H14z"/>
    <path fill="#22234b" d="M16 17h65v105H16z"/>
    <path fill="#171936" d="M18 19h61v99H18z"/>
    <path fill="#393a69" d="M17 20h2v98h-2zM79 20h2v98h-2zM23 22h48v2H23z"/>
    <path fill="#090d23" d="M34 71h4v9h16v10h13v13h-3V93H51V83H34zM59 70h3v9h8v20h-3V82h-8z"/>
    <path fill="#080b21" d="M22 31h3v-3h47v3h3v43H22z"/>
    <path fill="#3a4072" d="M24 31h49v39H24z"/>
    <path fill="#1f254e" d="M26 33h45v36H26z"/>
    <path fill="#0d1432" d="M27 34h43v30H27z"/>
    <path fill="currentColor" d="M29 36h16v2H29zM48 36h6v2h-6zM65 66h4v2h-4z"/>
    <path fill="#343b6e" d="M29 41h38v1H29zM29 48h38v1H29zM29 55h38v1H29zM38 40h1v22h-1zM48 40h1v22h-1zM58 40h1v22h-1z"/>
    <path fill="currentColor" opacity=".76" d="M29 54h3v7h-3zM34 49h3v12h-3zM39 52h3v9h-3zM44 46h3v15h-3zM49 43h3v18h-3zM54 51h3v10h-3zM59 49h3v12h-3zM64 45h3v16h-3z"/>
    <path fill="#0a0b23" d="M59 102h23v37H59z"/>
    <path fill="#353964" d="M61 104h19v32H61z"/>
    <path fill="#171c39" d="M64 107h14v7H64zM64 116h14v7H64zM64 125h14v7H64z"/>
    <path fill="currentColor" d="M66 109h3v2h-3zM66 118h3v2h-3zM66 127h3v2h-3zM72 118h3v2h-3z"/>
    <path fill="#090d27" d="M85 9h6v124h-6z"/>
    <path fill="#5d49b6" d="M86 20h4v63h-4zM86 91h4v26h-4z"/>
    <path fill="#a59dff" d="M87 22h2v60h-2zM87 92h2v24h-2z"/>
    <use xlink:href="#plant" x="38" y="140"/>
  </g>`;

const tradingDesk = `
  <g id="consoleSide">
    <path fill="#070b23" d="M-56 -41h3v-3h14v-2h20v25h-17v2h-20z"/>
    <path fill="#424a83" d="M-54 -41h14v-2h19v20h-16v2h-17z"/>
    <path fill="#11193a" d="M-52 -39h13v-2h16v15h-14v2h-15z"/>
    <path fill="#2f4070" d="M-50 -36h11v2h-11zM-50 -32h9v2h-9zM-50 -28h12v2h-12zM-36 -38h11v2h-11zM-36 -31h10v2h-10z"/>
    <path fill="currentColor" opacity=".85" d="M-50 -37h6v2h-6zM-50 -33h3v2h-3zM-50 -29h9v2h-9zM-36 -38h8v2h-8zM-36 -34h6v2h-6zM-36 -30h4v2h-4z"/>
    <path fill="#141933" d="M-42 -22h5v5h4v2h-14v-2h5z"/>
    <path fill="#6b6fa2" d="M-47 -17h14v1h-14z"/>
  </g>
  <g id="desk">
    <path fill="#080a21" opacity=".7" d="M-62 -17H62v29h-5v6H47v3h-94v-3h-10v-6h-5z"/>
    <path fill="#0b0e22" d="M-58 -12H58v26H39V6h-78v8h-19z"/>
    <path fill="#2f315b" d="M-55 2h14v9h-14zM41 2h14v9H41z"/>
    <path fill="#494a78" d="M-54 3h12v4h-12zM42 3h12v4H42z"/>
    <path fill="#131732" d="M-50 4h5v2h-5zM45 4h5v2h-5z"/>
    <path fill="#090c26" d="M-59 -25H59v4h3V1h-3v2H-59V1h-3v-22h3z"/>
    <path fill="#39396b" d="M-59 -18H59v18H-59z"/>
    <path fill="#606195" d="M-57 -23H57v4h2v13H-59v-13h2z"/>
    <path fill="#414875" d="M-56 -22H56v5h2v9H-58v-9h2z"/>
    <path fill="#757aac" d="M-58 -7H58v2H-58z"/>
    <path fill="#232749" d="M-58 -4H58v2H-58z"/>
    <path fill="currentColor" opacity=".7" d="M-56 -4h24v1h-24zM32 -4h24v1H32z"/>
    <use xlink:href="#consoleSide"/>
    <use xlink:href="#consoleSide" transform="scale(-1 1)"/>
    <path fill="#10132c" d="M-4 -29h8v11h8v3h-24v-3h8z"/>
    <path fill="#090c21" d="M-20 -52h40v2h2v27h-44v-27h2z"/>
    <path fill="#586094" d="M-20 -50h40v25h-40z"/>
    <path fill="#10142d" d="M-19 -48h38v22h-38z"/>
    <path fill="url(#glass)" d="M-17 -47h34v19h-34z"/>
    <path fill="#323f6d" d="M-17 -42h34v1h-34zM-17 -36h34v1h-34zM-9 -47h1v19h-1zM-1 -47h1v19h-1zM7 -47h1v19H7z"/>
    <path fill="currentColor" d="M15 -26h3v1h-3z"/>
    <path fill="#111632" d="M-42 -14h21v7h-21zM23 -14h13v7H23z"/>
    <path fill="url(#keys)" d="M-41 -13h19v5h-19zM24 -13h11v5H24z"/>
    <path fill="#151832" d="M39 -13h6v6h-6z"/>
    <path fill="#b4b0ce" d="M40 -14h4v5h-4z"/>
    <path fill="#191c3b" d="M-23 -9h3v-6h40v6h3v19h-4v6h-38v-6h-4z"/>
    <path fill="#393d68" d="M-21 -7h3v15h-3zM18 -7h3v15h-3z"/>
    <path fill="#21254a" d="M-19 8h38v5h-38z"/>
    <path fill="#385184" d="M-18 12h36v2h-36z"/>
    <path fill="#a4accc" d="M-54 -16h3v-2h5v7h-2v2h-5v-2h-2v-4h1z"/>
    <path fill="#394469" d="M-53 -15h2v3h-2zM-50 -17h4v2h-4z"/>
    <path fill="currentColor" d="M-50 -11h4v1h-4zM50 -14h4v2h-4z"/>
  </g>
  <g id="trace">
    <path fill="currentColor" opacity=".17" d="M-16 -34h6v-5h6v5h6v-6h4v-4h5v6h5v9h-32z"/>
    <path fill="currentColor" d="M-16 -34h5v-4h2v-2h5v4h3v2h3v-6h4v-4h5v4h5v2h-7v-4H8v4H4v6h-7v-2h-3v-4h-1v2h-2v4h-7z"/>
  </g>
  <g id="meter">
    <path fill="currentColor" d="M-15 -34h3v4h-3zM-10 -39h3v9h-3zM-5 -36h3v6h-3zM0 -42h3v12H0zM5 -39h3v9H5zM10 -44h3v14h-3z"/>
    <path fill="#cdd4ff" d="M-15 -37h3v1h-3zM-10 -42h3v1h-3zM-5 -39h3v1h-3zM0 -45h3v1H0zM5 -42h3v1H5z"/>
  </g>
  <g id="wave">
    <path fill="currentColor" d="M-16 -38h5v-4h3v9h2v-5h3v-6h3v12h2v-6h3v-4h3v6h4v-2h4v2h-2v2H6v-5H5v4H4v5h-6v-9h-1v3h-1v5h-6v-8h-1v3h-5z"/>
  </g>`;

function desk(x: number, y: number, color: string, panel: string, mirrored = false) {
  return `<g transform="translate(${x} ${y}) scale(${mirrored ? -1 : 1} 1)" color="${color}">
    <ellipse fill="url(#blue)" cy="-31" rx="79" ry="34" opacity=".34"/>
    <use xlink:href="#desk"/><use xlink:href="#${panel}"/>
  </g>`;
}

const lounge = `
  <g id="cushion">
    <path fill="#261f4e" d="M-14 0h28v20h-28z"/>
    <path fill="#52448c" d="M-13 1h26v16h-26z"/>
    <path fill="#6a5aa9" d="M-12 1h24v3h-24zM-13 4h2v10h-2z"/>
    <path fill="#443772" d="M-11 15h23v2h-23zM-2 7h4v3h-4z"/>
    <path fill="#41366a" d="M-13 21h26v13h-26z"/>
    <path fill="#64549d" d="M-13 22h26v8h-26z"/>
    <path fill="#8070bc" d="M-12 22h24v2h-24z"/>
  </g>
  <g id="lounge">
    <path fill="#0a1028" d="M-58 0H58v75H-58z"/>
    <path fill="#20214b" d="M-55 3H55v69H-55z"/>
    <path fill="none" stroke="#46427b" stroke-width="2" d="M-51 6H51v63H-51zM-47 10h94v55h-94z"/>
    <path fill="#090c24" d="M-45 -15h90v4h4V3h6v25H43v5h-86v-5h-12V3h6v-14h4z"/>
    <path fill="#463580" d="M-45 -13h90v3h2v28h-94v-28h2z"/>
    <path fill="#9787cf" d="M-43 -13h86v3h-86z"/>
    <use xlink:href="#cushion" x="-28" y="-10"/><use xlink:href="#cushion" y="-10"/>
    <use xlink:href="#cushion" x="28" y="-10"/>
    <path fill="#42336e" d="M-52 3h10v21h-10zM42 3h10v21H42zM-42 24h84v3h-84z"/>
    <path fill="#8671c7" d="M-52 4h10v11h-10zM42 4h10v11H42z"/>
    <path fill="#a795e0" d="M-52 4h10v3h-10zM42 4h10v3H42z"/>
    <path fill="#33578e" d="M-39 0h5v-3h9v3h3v12h-8v3h-9z"/>
    <path fill="#42a4b4" d="M-38 0h6v-2h6v4h2v8h-8v2h-6z"/>
    <path fill="#77c9cd" d="M-38 0h6v2h-6zM-32 -2h6v2h-6z"/>
    <path fill="#9d508e" d="M23 0h12v3h4v12H26v-3h-3z"/>
    <path fill="#da7598" d="M24 0h10v3h3v9H27V9h-3z"/>
    <path fill="#0d1029" d="M-32 36h64v22h-5v4h-54v-4h-5z"/>
    <path fill="#343962" d="M-29 39h58v17h-58z"/>
    <path fill="#59618d" d="M-29 37h58v14h-58z"/>
    <path fill="#7d86b1" d="M-28 37h56v2h-56z"/>
    <path fill="#35365f" d="M3 40h14v9H3z"/>
    <path fill="#bbafcf" d="M3 39h13v8H3z"/><path fill="#895690" d="M3 38h13v7H3z"/>
    <path fill="#236459" d="M-15 41h9v6h-9z"/>
    <path fill="#48bc94" d="M-16 37h4v-4h3v5h3v-2h4v5h-5v2h-7v-2h-4v-4z"/>
    <path fill="#e9b18f" d="M-14 43h7v5h-7z"/>
  </g>`;

const wall = `
  <path fill="url(#wall)" d="M0 0h480v141H0z"/>
  <path fill="url(#wallLight)" d="M0 0h480v141H0z"/>
  <path fill="#0a0c24" d="M0 0h480v12H0zM0 128h480v16H0z"/>
  <path fill="#393a74" d="M0 11h480v2H0zM0 131h480v5H0z"/>
  <path fill="#705cad" d="M0 132h480v1H0z"/>
  <path fill="#302357" d="M0 139h480v3H0z"/>
  <path fill="#593aa8" d="M15 141h450v2H15z"/>
  <ellipse fill="url(#violet)" cx="240" cy="125" rx="211" ry="40"/>
  ${[19, 99, 179, 259, 339, 419].map(x => `<g transform="translate(${x} 4)">
    <path fill="#452f94" d="M-2 0h46v6H-2z"/><path fill="#9075fc" d="M0 1h42v3H0z"/>
    <path fill="#cbc3ff" d="M1 1h40v1H1z"/><ellipse fill="url(#violet)" cx="21" cy="4" rx="43" ry="18"/>
  </g>`).join('')}
  <use xlink:href="#sideWall" color="#57bded"/>
  <use xlink:href="#sideWall" color="#bc87f6" transform="translate(480) scale(-1 1)"/>
  <path fill="#090b22" d="M98 13h284v3h5v112h-4v4H97v-4h-4V16h5z"/>
  <path fill="#4b4c83" d="M99 15h282v3h4v106h-4v4H99v-4h-4V18h4z"/>
  <path fill="#8387c5" d="M100 15h280v2H100zM95 19h2v102h-2z"/>
  <path fill="#2c2c59" d="M99 18h282v3h2v101h-3v4H100v-4h-3V21h2z"/>
  <path fill="#141730" d="M101 21h278v101H101z"/>
  <path fill="#5369aa" d="M103 23h274v97H103z"/>
  <path fill="#0c0f27" d="M104 24h272v95H104z"/>
  <path fill="#080f23" d="M105 26h270v92H105z"/>
  <path fill="url(#louvers)" d="M113 122h50v4h-50zM317 122h50v4h-50z"/>
  <path fill="#76e6db" d="M235 123h10v2h-10z"/>
  <path fill="#c0aeff" d="M99 18h2v2h-2zM379 18h2v2h-2zM99 122h2v2h-2zM379 122h2v2h-2z"/>`;

const svg = `<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"
  width="480" height="500" viewBox="0 0 480 500" shape-rendering="crispEdges">
  <defs>${floor}${fixtures}${tradingDesk}${lounge}</defs>
  <path fill="url(#tile)" d="M0 0h480v500H0z"/>
  <use xlink:href="#aisle" x="161" y="144"/><use xlink:href="#aisle" x="319" y="144"/>
  ${wall}
  <use xlink:href="#edge"/><use xlink:href="#edge" transform="translate(480) scale(-1 1)"/>
  ${desk(82, 209, '#5bddc5', 'trace')}
  ${desk(240, 209, '#6ab3fc', 'meter', true)}
  ${desk(398, 209, '#b28bf7', 'wave')}
  ${desk(82, 325, '#6fb1ff', 'meter')}
  ${desk(240, 325, '#c18aff', 'trace', true)}
  ${desk(398, 325, '#4fdcc9', 'trace')}
  ${desk(82, 441, '#c68bfa', 'wave', true)}
  <use xlink:href="#lounge" x="240" y="406"/>
  ${desk(398, 441, '#71b6ff', 'meter', true)}
  <path fill="#0a0c25" d="M0 491h480v9H0z"/>
  <path fill="#434176" d="M0 492h480v2H0z"/>
  <path fill="#6b58b1" d="M25 495h115v2H25zM183 495h114v2H183zM340 495h115v2H340z"/>
</svg>`;

export const roomArtwork = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
