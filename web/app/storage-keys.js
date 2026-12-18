// localStorage key constants. All persisted UI state keys live here under
// the "sturddle:" namespace so the prefix and every key string have one
// source of truth -- a typo in a raw key silently splits read from write.

export const STORAGE_KEY = {
  // File-picker last-directory, exe-filter and table state (prefix; picker
  // title appended).
  FS_PICKER_LAST_PREFIX: "sturddle:fs-picker:last:",
  FS_PICKER_EXE_ONLY_PREFIX: "sturddle:fs-picker:exeOnly:",
  FS_PICKER_LAYOUT_PREFIX: "sturddle:fs-picker:layout:",
  FS_PICKER_SORT_PREFIX: "sturddle:fs-picker:sort:",

  // Engines list view state.
  ENGINES_LAYOUT: "sturddle:engines:layout",
  ENGINES_HEADER_SORT: "sturddle:engines:headerSort",
  // Legacy scalar name-sort, superseded by ENGINES_HEADER_SORT. Kept only so
  // the stale entry can be cleared on mount; safe to drop once users migrate.
  ENGINES_SORT_ORDER_LEGACY: "sturddle:engines:sortOrder",
  ENGINES_SETTINGS_LAYOUT: "sturddle:engines:settings:layout",

  // Import dialog recents cache.
  IMPORT_RECENTS: "sturddle:import:recent",
  IMPORT_OPEN_AT_END: "sturddle:import:openAtEnd",
  OPENINGS_LAYOUT: "sturddle:openings:layout",
  OPENINGS_SORT: "sturddle:openings:sort",

  // Active perspective + per-view flip.
  ACTIVE_PERSPECTIVE: "sturddle:active-perspective",
  VIEW_FLIPPED: "sturddle:view:flipped",

  // Ribbon docking + floating geometry.
  RIBBON_SIDE: "sturddle:ribbon:side",
  RIBBON_GEO: "sturddle:ribbon:geo",
  RIBBON_ORIENT: "sturddle:ribbon:orient",

  // Legacy player name (pre-0.5.2): now a server setting; kept only so
  // the one-time boot migration can read + clear it.
  PLAYER_NAME: "sturddle:player_name",

  // AI window state.
  AI_GEO: "sturddle:ai:geo",
  AI_WIN_STATE: "sturddle:ai:winstate",
  AI_DOCKED: "sturddle:ai:docked",
  AI_TITLE_MODEL: "sturddle:ai:title-model",
  AI_THINKING_OPEN: "sturddle:ai:thinking-open",
  AI_FADE: "sturddle:ai:fade",
  AI_INK: "sturddle:ai:ink",

  // Commentary window state.
  COMMENTARY_GEO: "sturddle:commentary:geo",
  COMMENTARY_WIN_STATE: "sturddle:commentary:winstate",
  COMMENTARY_DOCKED: "sturddle:commentary:docked",

  // Play dock + UCI-log + PV-table + eval-strip window state.
  PLAY_DOCK_GROW: "sturddle:play:dockGrow",
  PLAY_DOCK_DEST: "sturddle:play:dockDest",
  PLAY_RAIL_LIFT: "sturddle:play:railLift",
  EVALBAR_GEO: "sturddle:evalbar:geo",
  EVALBAR_WIN_STATE: "sturddle:evalbar:winstate",
  EVALBAR_DOCKED: "sturddle:evalbar:docked",
  EVALBAR_FADE: "sturddle:evalbar:fade",
  UCILOG_GEO: "sturddle:ucilog:geo",
  UCILOG_WIN_STATE: "sturddle:ucilog:winstate",
  UCILOG_DOCKED: "sturddle:ucilog:docked",
  UCILOG_OPEN: "sturddle:ucilog:open",
  UCILOG_FADE: "sturddle:ucilog:fade",
  PVTABLE_GEO: "sturddle:pvtable:geo",
  PVTABLE_WIN_STATE: "sturddle:pvtable:winstate",
  PVTABLE_DOCKED: "sturddle:pvtable:docked",
  PVTABLE_FADE: "sturddle:pvtable:fade",
  PVTABLE_INK: "sturddle:pvtable:ink",
  PVTABLE_OPEN: "sturddle:pvtable:open",
  // Column layout; the value predates it (saved widths migrate).
  PVTABLE_LAYOUT: "sturddle:pvtable:colWidths",
  VIEW_UCILOG_OPEN: "sturddle:view:ucilog:open",
  VIEW_PVTABLE_OPEN: "sturddle:view:pvtable:open",

  // Tournament workspace + list state.
  TOURNAMENT_UX: "sturddle:tournament:ux",
  STUDIO_SPLIT_ROW: "sturddle:studio:splitRow",
  STUDIO_SPLIT_COL: "sturddle:studio:splitCol",
  STUDIO_SNAP_ROWS: "sturddle:studio:snapRows",
  STUDIO_SELECTED_ID: "sturddle:studio:selectedId",
  STUDIO_BOARDS_PREFIX: "sturddle:studio:boards:",
  STUDIO_TAB_LEFT: "sturddle:studio:tabLeft",
  STUDIO_TAB_RIGHT: "sturddle:studio:tabRight",
  STUDIO_LEFT_FOLDED: "sturddle:studio:leftFolded",
  STUDIO_LEFT_FADE: "sturddle:studio:leftFade",
  STUDIO_RIGHT_FADE: "sturddle:studio:rightFade",
  STUDIO_LEFT_INK: "sturddle:studio:leftInk",
  STUDIO_RIGHT_INK: "sturddle:studio:rightInk",
  FROST: "sturddle:frost",
  BOARD_FADE: "sturddle:board:fade",
  THEME_PRESET: "sturddle:theme:preset",
  STUDIO_TOURNEY_SORT: "sturddle:studio:tourneySort",
  STUDIO_TOURNEY_STACK: "sturddle:studio:tourneyStack",
  STUDIO_TOURNEY_LAYOUT: "sturddle:studio:tourneyLayout",
  STUDIO_HISTORY_SORT: "sturddle:studio:historySort",
  STUDIO_HISTORY_STACK: "sturddle:studio:historyStack",
  STUDIO_HISTORY_LAYOUT: "sturddle:studio:historyLayout",
  STUDIO_H2H_LAYOUT: "sturddle:studio:h2hLayout",
  STUDIO_ENGINES_SORT: "sturddle:studio:enginesSort",
  WORKSPACE_PREFIX: "sturddle:workspace:",
  // Column layout; the value predates it (saved widths migrate).
  LIVE_PVTABLE_LAYOUT: "sturddle:live:pvtable:colWidths",
  LIVE_INFO: "sturddle:live:info",
  TOURNAMENTS_STANDINGS_LAYOUT: "sturddle:tournaments:standingsLayout",
  TOURNAMENTS_STANDINGS_SORT: "sturddle:tournaments:standingsSort",
  TOURNAMENTS_STANDINGS_STACK: "sturddle:tournaments:standingsStack",
  TOURNAMENTS_STANDINGS_VIEW: "sturddle:tournaments:standingsView",
  TOURNAMENTS_CROSSTABLE_LAYOUT: "sturddle:tournaments:crosstableLayout",
  TOURNAMENTS_CROSSTABLE_SORT: "sturddle:tournaments:crosstableSort",
  TOURNAMENTS_ENGINES_SORT: "sturddle:tournaments:enginesSort",
  TOURNAMENTS_SORT_BY: "sturddle:tournaments:sortBy",
  TOURNAMENTS_SORT_ASC: "sturddle:tournaments:sortAsc",
};
