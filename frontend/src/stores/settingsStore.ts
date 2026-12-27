import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";
import { skipUnchangedWrites, swallowStorageErrors } from "./persistGuard";
import {
  ARTISTS_PER_PAGE_OPTIONS,
  COPY_TRACK_FORMATS,
  DEFAULT_ARTISTS_PER_PAGE,
  DEFAULT_COPY_TRACK_FORMAT,
  DEFAULT_DIG_PAGE_SIZE,
  DEFAULT_DIG_SEEDS_PAGE_SIZE,
  DEFAULT_DIG_SEEDS_VIEW_STYLE,
  DEFAULT_DIG_VIEW_STYLE,
  DEFAULT_PROFILES,
  DEFAULT_SETTINGS,
  DIG_PAGE_SIZE_OPTIONS,
  DIG_SEEDS_PAGE_SIZE_OPTIONS,
  DIG_VIEW_STYLES,
  PROFILE_LIMITS,
  SETTINGS_STORE_VERSION,
  SettingsSchema,
  TasteProfileSchema,
  createTasteProfile,
  migrateSettings,
  parseSettingsPatch,
  sanitizeArtistsPerPage,
} from "./settingsHelpers";
import type {
  AccentTheme,
  ArtistsPerPage,
  CopyTrackFormat,
  DigPageSize,
  DigSeedsPageSize,
  DigViewStyle,
  KeyMatchMode,
  M3u8PathMode,
  MaxKeyDistance,
  MaxPerArtist,
  PersistedSettings,
  PostDownload,
  RowDensity,
  TasteMode,
  TasteProfile,
} from "./settingsHelpers";

export {
  ARTISTS_PER_PAGE_OPTIONS,
  COPY_TRACK_FORMATS,
  DEFAULT_ARTISTS_PER_PAGE,
  DEFAULT_COPY_TRACK_FORMAT,
  DEFAULT_DIG_PAGE_SIZE,
  DEFAULT_DIG_SEEDS_PAGE_SIZE,
  DEFAULT_DIG_SEEDS_VIEW_STYLE,
  DEFAULT_DIG_VIEW_STYLE,
  DEFAULT_PROFILES,
  DIG_PAGE_SIZE_OPTIONS,
  DIG_SEEDS_PAGE_SIZE_OPTIONS,
  DIG_VIEW_STYLES,
  PROFILE_LIMITS,
  SettingsSchema,
  TasteProfileSchema,
  sanitizeArtistsPerPage,
};
export type {
  AccentTheme,
  ArtistsPerPage,
  CopyTrackFormat,
  DigPageSize,
  DigSeedsPageSize,
  DigViewStyle,
  KeyMatchMode,
  M3u8PathMode,
  MaxKeyDistance,
  MaxPerArtist,
  PersistedSettings,
  PostDownload,
  RowDensity,
  TasteMode,
  TasteProfile,
};

export interface SettingsState extends PersistedSettings {
  update: (patch: Partial<SettingsState>) => void;
  addProfile: (name: string) => string;
  updateProfile: (id: string, patch: Partial<Omit<TasteProfile, "id">>) => void;
  deleteProfile: (id: string) => void;
  setActiveProfile: (id: string) => void;
  resetToDefaults: () => void;
  exportJson: () => string;
  importJson: (raw: string) => void;
}

function extractPersistedSettings(state: SettingsState): PersistedSettings {
  const {
    update: _update,
    addProfile: _addProfile,
    updateProfile: _updateProfile,
    deleteProfile: _deleteProfile,
    setActiveProfile: _setActiveProfile,
    resetToDefaults: _resetToDefaults,
    exportJson: _exportJson,
    importJson: _importJson,
    ...persisted
  } = state;
  return persisted;
}

export const useSettingsStore = create<SettingsState>()(
  persist(
    (set, get) => ({
      ...DEFAULT_SETTINGS,

      update: (patch) =>
        set((state) => {
          const validated = parseSettingsPatch(patch as Record<string, unknown>);
          return Object.keys(validated).length > 0 ? validated : state;
        }),

      addProfile: (name) => {
        const id = `custom-${Date.now().toString(36)}`;
        const created = createTasteProfile(
          id,
          name.trim().slice(0, 40) || "Untitled profile",
        );
        set((state) => ({ profiles: [...state.profiles, created] }));
        return id;
      },

      updateProfile: (id, patch) =>
        set((state) => ({
          profiles: state.profiles.map((p) =>
            p.id === id ? TasteProfileSchema.parse({ ...p, ...patch, id: p.id }) : p,
          ),
        })),

      deleteProfile: (id) =>
        set((state) => {
          if (state.profiles.length <= 1) return state;
          const profiles = state.profiles.filter((p) => p.id !== id);
          const activeProfileId =
            state.activeProfileId === id ? profiles[0].id : state.activeProfileId;
          return { profiles, activeProfileId };
        }),

      setActiveProfile: (id) =>
        set((state) =>
          state.profiles.some((p) => p.id === id) ? { activeProfileId: id } : state,
        ),

      resetToDefaults: () =>
        set({
          ...DEFAULT_SETTINGS,
          profiles: DEFAULT_PROFILES.map((p) => ({ ...p })),
        }),

      exportJson: () =>
        JSON.stringify(
          {
            app: "digdeeper",
            version: SETTINGS_STORE_VERSION,
            settings: SettingsSchema.parse(extractPersistedSettings(get())),
          },
          null,
          2,
        ),

      importJson: (raw) => {
        let parsed: unknown;
        try {
          parsed = JSON.parse(raw);
        } catch {
          throw new Error("That file is not valid JSON.");
        }
        const root = parsed as Record<string, unknown> | null;
        const incoming =
          root && typeof root === "object" && !Array.isArray(root) && "settings" in root
            ? root.settings
            : root;
        if (!incoming || typeof incoming !== "object" || Array.isArray(incoming)) {
          throw new Error("No settings object found in that file.");
        }
        const patch = parseSettingsPatch(incoming as Record<string, unknown>);
        if (Object.keys(patch).length === 0) {
          throw new Error("No recognised DigDeeper settings in that file.");
        }
        set((state) => SettingsSchema.parse({ ...extractPersistedSettings(state), ...patch }));
      },
    }),
    {
      name: "digdeeper.settings.v1",
      version: SETTINGS_STORE_VERSION,
      storage: swallowStorageErrors(
        skipUnchangedWrites(createJSONStorage(() => localStorage)),
      ),
      migrate: (persisted, version) =>
        SettingsSchema.parse(migrateSettings(persisted, version)),
      merge: (persistedState, currentState) => ({
        ...currentState,
        ...SettingsSchema.parse(persistedState),
      }),
      partialize: extractPersistedSettings,
    },
  ),
);

/** The profile that currently drives For You and Dig. */
export function useActiveProfile(): TasteProfile {
  return useSettingsStore(
    (s) => s.profiles.find((p) => p.id === s.activeProfileId) ?? s.profiles[0],
  );
}
