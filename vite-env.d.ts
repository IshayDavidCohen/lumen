/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_BASE_URL: string;
  readonly VITE_WS_URL: string;
  readonly VITE_MOCK?: string;
  /** Assistant service; defaults to VITE_BASE_URL */
  readonly VITE_ASSISTANT_BASE_URL?: string;
  /** Mock the assistant only; defaults to VITE_MOCK */
  readonly VITE_ASSISTANT_MOCK?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
