<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
const props = withDefaults(defineProps<{ name: string; size?: number }>(), { size: 18 })

const PATHS: Record<string, string> = {
  pie: 'M11 3.1A9 9 0 1 0 20.9 13H11z M14 2.6V10h7.4A8 8 0 0 0 14 2.6z',
  hive: 'M12 2.5 20.5 7.3v9.4L12 21.5l-8.5-4.8V7.3z M8.5 10.5h3l1.2 1.2h3v4.3h-7.2z',
  folder: 'M3 7.5A2 2 0 0 1 5 5.5h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z',
  file: 'M6.5 3h7.5l4 4v14h-11.5z M14 3v4h4',
  link: 'M10 14a4 4 0 0 0 5.66 0l3-3a4 4 0 0 0-5.66-5.66l-1 1 M14 10a4 4 0 0 0-5.66 0l-3 3a4 4 0 0 0 5.66 5.66l1-1',
  upload: 'M12 16V4 M7 9l5-5 5 5 M4 20h16',
  download: 'M12 4v12 M7 11l5 5 5-5 M4 20h16',
  plus: 'M12 5v14 M5 12h14',
  trash: 'M4 7h16 M9.5 7V4h5v3 M6 7l1 13h10l1-13',
  refresh: 'M20 11a8 8 0 1 0-2.3 5.7 M20 4v7h-7',
  edit: 'M4 20h4L19 9l-4-4L4 16z M13 7l4 4',
  star: 'M12 3.5l2.6 5.3 5.9.9-4.25 4.1 1 5.8L12 16.9l-5.25 2.7 1-5.8L3.5 9.7l5.9-.9z',
  clock: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18z M12 7v5l3 2',
  'file-plus': 'M6.5 3h7.5l4 4v14h-11.5z M14 3v4h4 M12 11v6 M9 14h6',
  rename: 'M4 7h9 M4 12h6 M4 17h5 M14 20h3l5-5-3-3-5 5z',
  save: 'M5 4h11l3 3v13H5z M8 4v5h7V4 M8 20v-6h8v6',
  move: 'M5 12h14 M13 6l6 6-6 6',
  users: 'M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8z M2 21a7 7 0 0 1 14 0 M16 3.5a4 4 0 0 1 0 7 M22 21a7 7 0 0 0-4-6.3',
  list: 'M8 6h13 M8 12h13 M8 18h13 M3.5 6h.01 M3.5 12h.01 M3.5 18h.01',
  activity: 'M3 12h4l3-8 4 16 3-8h4',
  database: 'M4 6c0-1.7 3.6-3 8-3s8 1.3 8 3-3.6 3-8 3-8-1.3-8-3z M4 6v12c0 1.7 3.6 3 8 3s8-1.3 8-3V6 M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3',
  user: 'M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8z M4 21a8 8 0 0 1 16 0',
  logout: 'M15 4h4v16h-4 M10 8l-4 4 4 4 M6 12h10',
  right: 'M9 6l6 6-6 6',
  up: 'M6 15l6-6 6 6',
  down: 'M6 9l6 6 6-6',
  x: 'M6 6l12 12 M18 6 6 18',
  check: 'M5 12l5 5 9-11',
  bell: 'M6 16v-5a6 6 0 0 1 12 0v5l1.5 2.5h-15z M10 21h4',
  send: 'M21 3 3 10.5l7 2.5 2.5 7z M21 3 10 13',
  restore: 'M4 10h11a5 5 0 0 1 0 10H9 M8 6 4 10l4 4',
  globe: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18z M3 12h18 M12 3c2.5 3 2.5 15 0 18 M12 3c-2.5 3-2.5 15 0 18',
  key: 'M14.5 4a5.5 5.5 0 1 1-4.9 8H3v3h3v3h3v-3h.6a5.5 5.5 0 0 0 4.9-11z M16.5 8.5h.01',
  menu: 'M4 6h16 M4 12h16 M4 18h16',
  stop: 'M7 7h10v10H7z',
  copy: 'M8 8h11v12H8z M5 16H4V4h11v1',
  image: 'M4 5h16v14H4z M4 16l5-5 4 4 2-2 5 5 M15.5 9.5h.01',
  film: 'M4 5h16v14H4z M8 5v14 M16 5v14 M4 9h4 M4 15h4 M16 9h4 M16 15h4',
  music: 'M9 18V6l11-2v12 M9 18a3 3 0 1 1-6 0 3 3 0 0 1 6 0z M20 16a3 3 0 1 1-6 0 3 3 0 0 1 6 0z',
  doc: 'M6.5 3h7.5l4 4v14h-11.5z M14 3v4h4 M9 12h6 M9 16h6',
  grid: 'M4 4h7v7H4z M13 4h7v7h-7z M4 13h7v7H4z M13 13h7v7h-7z',
  left: 'M15 6l-6 6 6 6',
  external: 'M14 4h6v6 M20 4l-9 9 M18 14v6H4V6h6',
  archive: 'M3 4h18v4H3z M5 8v12h14V8 M10 12h4',
  search: 'M11 4a7 7 0 1 0 0 14a7 7 0 0 0 0-14z M20 20l-4.2-4.2',
  share: 'M18 8a3 3 0 1 0 0-6 3 3 0 0 0 0 6z M6 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z M18 22a3 3 0 1 0 0-6 3 3 0 0 0 0 6z M8.6 13.5l6.8 4 M15.4 6.5l-6.8 4',
  phone: 'M7 2.5h10v19H7z M11 18.5h2',
  monitor: 'M3 4.5h18v12H3z M8 20.5h8 M12 16.5v4',
  lock: 'M6 11h12v10H6z M8.5 11V7.5a3.5 3.5 0 0 1 7 0V11',
}
</script>

<template>
  <svg
    :width="props.size"
    :height="props.size"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    stroke-width="1.8"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
  >
    <path :d="PATHS[props.name] ?? PATHS.list" />
  </svg>
</template>
