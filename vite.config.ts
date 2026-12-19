import { defineConfig } from 'vite';
import {readFileSync} from 'node:fs';

export default defineConfig({
  define:{__APP_VERSION__:JSON.stringify(JSON.parse(readFileSync(new URL('./package.json',import.meta.url),'utf8')).version)},
  server: { host: '127.0.0.1' },
  build: { target: 'es2022', sourcemap: false },
});
