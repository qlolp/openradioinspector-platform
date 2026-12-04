import { WaterfallRenderer } from '../waterfall-renderer';
import type { DisplaySweep } from '../types';
import { waterfallPixels, type FrequencyRange } from '../spectrum-view';
import { height } from './fixture';

// WebGPU flags are runtime globals. The pinned DOM library only types their numeric uses.
declare const GPUTextureUsage: {
  TEXTURE_BINDING: number;
  COPY_DST: number;
  RENDER_ATTACHMENT: number;
  COPY_SRC: number;
};
declare const GPUBufferUsage: { UNIFORM: number; COPY_DST: number; MAP_READ: number };
declare const GPUMapMode: { READ: number };

export type Kind = 'Current renderer' | 'Worker OffscreenCanvas' | 'WebGPU';
export interface Engine {
  mode: string;
  graphicsIdentity?: string;
  draw(history: DisplaySweep[], additions: DisplaySweep[]): Promise<string>;
  pixels(rows: number): Promise<Uint8Array | Uint8ClampedArray>;
  dispose(): void;
}
export async function openEngine(
  kind: Kind,
  host: HTMLElement,
  width: number,
  band: FrequencyRange,
  failed: (why: string) => void,
): Promise<Engine> {
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  host.replaceChildren(canvas);
  if (kind === 'Current renderer') {
    const fallback = document.createElement('canvas');
    host.append(fallback);
    let mode = '';
    const renderer = new WaterfallRenderer(
      canvas,
      fallback,
      (name) => {
        mode = name;
        canvas.hidden = !name.startsWith('WebGL2');
        fallback.hidden = !canvas.hidden;
      },
      band,
      width,
    );
    let rows: DisplaySweep[] = [];
    const contextLost = (e: Event) => {
      e.preventDefault();
      renderer.lost(rows);
      failed('WebGL context lost');
    };
    canvas.addEventListener('webglcontextlost', contextLost);
    const gl = canvas.getContext('webgl2');
    const info = gl?.getExtension('WEBGL_debug_renderer_info');
    return {
      graphicsIdentity: info ? String(gl!.getParameter(info.UNMASKED_RENDERER_WEBGL)) : undefined,
      get mode() {
        return mode;
      },
      async draw(history) {
        rows = history;
        renderer.update(rows);
        return renderer.newestId;
      },
      async pixels(n) {
        if (canvas.hidden) return fallback.getContext('2d')!.getImageData(0, 0, width, n).data;
        const gl = canvas.getContext('webgl2')!;
        renderer.update(rows);
        const bytes = new Uint8Array(width * n * 4),
          reversed = bytes.slice();
        gl.readPixels(0, height - n, width, n, gl.RGBA, gl.UNSIGNED_BYTE, bytes);
        for (let i = 0; i < n; i++)
          reversed.set(bytes.subarray(i * width * 4, (i + 1) * width * 4), (n - 1 - i) * width * 4);
        return reversed;
      },
      dispose() {
        canvas.removeEventListener('webglcontextlost', contextLost);
        renderer.dispose();
        gl?.getExtension('WEBGL_lose_context')?.loseContext();
      },
    };
  }
  if (kind === 'Worker OffscreenCanvas') {
    const off = canvas.transferControlToOffscreen();
    const worker = new Worker(new URL('./offscreen.worker.ts', import.meta.url), {
      type: 'module',
    });
    type Reply = { newestId: string; pixels: Uint8ClampedArray; error?: string };
    let pending: { resolve: (v: Reply) => void; reject: (e: Error) => void } | undefined;
    const failure = (why: string) => {
      if (pending) {
        pending.reject(Error(why));
        pending = undefined;
      } else failed(why);
    };
    worker.onerror = (e) => failure(e.message || 'Worker failed');
    worker.onmessage = ({ data }: MessageEvent<Reply>) => {
      if (data.error) failure(data.error);
      else {
        pending?.resolve(data);
        pending = undefined;
      }
    };
    async function ask(message: object, transfer: Transferable[] = []) {
      let timer = 0;
      try {
        return await new Promise<Reply>((resolve, reject) => {
          pending = { resolve, reject };
          timer = window.setTimeout(() => failure('Worker response timed out'), 5000);
          worker.postMessage(message, transfer);
        });
      } finally {
        clearTimeout(timer);
      }
    }
    try {
      await ask({ canvas: off, rows: [] }, [off]);
    } catch (e) {
      worker.terminate();
      throw e;
    }
    return {
      mode: kind,
      async draw(_history, rows) {
        return (await ask({ rows, band })).newestId;
      },
      async pixels(n) {
        return (await ask({ probe: n })).pixels;
      },
      dispose: () => worker.terminate(),
    };
  }
  const adapter = await navigator.gpu?.requestAdapter();
  if (!adapter) throw Error('WebGPU adapter unavailable');
  const device = await adapter.requestDevice();
  let disposed = false;
  const release = () => {
    disposed = true;
    device.destroy();
  };
  device.lost.then((info) => {
    if (!disposed) failed('WebGPU device lost: ' + info.reason);
  });
  device.addEventListener('uncapturederror', (e) => {
    if (!disposed) failed(e.error.message);
  });
  try {
    const context = canvas.getContext('webgpu');
    if (!(context instanceof GPUCanvasContext)) throw Error('WebGPU canvas unavailable');
    const format = navigator.gpu.getPreferredCanvasFormat();
    context.configure({
      device,
      format,
      alphaMode: 'opaque',
      usage: GPUTextureUsage.RENDER_ATTACHMENT | GPUTextureUsage.COPY_SRC,
    });
    const texture = device.createTexture({
      size: [width, height],
      format: 'rgba8unorm',
      usage: GPUTextureUsage.TEXTURE_BINDING | GPUTextureUsage.COPY_DST,
    });
    const state = device.createBuffer({
      size: 8,
      usage: GPUBufferUsage.UNIFORM | GPUBufferUsage.COPY_DST,
    });
    const shader = device.createShaderModule({
      code: `
      @group(0) @binding(0) var ring:texture_2d<f32>;
      @group(0) @binding(1) var<uniform> state:vec2u;
      @vertex fn vert(@builtin(vertex_index) i:u32)->@builtin(position) vec4f {
        let x=f32((i<<1u)&2u); let y=f32(i&2u);return vec4f(x*2.-1.,y*2.-1.,0.,1.);
      }
      @fragment fn frag(@builtin(position) p:vec4f)->@location(0) vec4f {
        let age=u32(p.y);if(age>=state.y){return vec4f(0.035,0.055,0.085,1.);}
        let row=(state.x+255u-age)%256u;return textureLoad(ring,vec2i(i32(p.x),i32(row)),0);
      }`,
    });
    const pipeline = await device.createRenderPipelineAsync({
      layout: 'auto',
      vertex: { module: shader, entryPoint: 'vert' },
      fragment: { module: shader, entryPoint: 'frag', targets: [{ format }] },
    });
    const group = device.createBindGroup({
      layout: pipeline.getBindGroupLayout(0),
      entries: [
        { binding: 0, resource: texture.createView() },
        { binding: 1, resource: { buffer: state } },
      ],
    });
    let head = 0,
      count = 0,
      newestId = '';
    const paint = (target: GPUTexture, encoder: GPUCommandEncoder) => {
      const pass = encoder.beginRenderPass({
        colorAttachments: [
          {
            view: target.createView(),
            loadOp: 'clear',
            clearValue: [0, 0, 0, 1],
            storeOp: 'store',
          },
        ],
      });
      pass.setPipeline(pipeline);
      pass.setBindGroup(0, group);
      pass.draw(3);
      pass.end();
    };
    return {
      mode:
        kind +
        ' · ' +
        ([adapter.info.vendor, adapter.info.architecture, adapter.info.description]
          .filter(Boolean)
          .join(' ') || 'adapter identity unavailable'),
      async draw(_history, rows) {
        for (const row of rows) {
          device.queue.writeTexture(
            { texture, origin: [0, head] },
            waterfallPixels(row, width, band),
            { bytesPerRow: width * 4 },
            [width, 1],
          );
          head = (head + 1) % height;
          count = Math.min(count + 1, height);
          newestId = row.id;
        }
        device.queue.writeBuffer(state, 0, new Uint32Array([head, count]));
        const encoder = device.createCommandEncoder();
        paint(context.getCurrentTexture(), encoder);
        device.queue.submit([encoder.finish()]);
        await device.queue.onSubmittedWorkDone();
        return newestId;
      },
      async pixels(n) {
        const probe = context.getCurrentTexture();
        const stride = Math.ceil((width * 4) / 256) * 256;
        const read = device.createBuffer({
          size: stride * n,
          usage: GPUBufferUsage.COPY_DST | GPUBufferUsage.MAP_READ,
        });
        try {
          const encoder = device.createCommandEncoder();
          paint(probe, encoder);
          encoder.copyTextureToBuffer({ texture: probe }, { buffer: read, bytesPerRow: stride }, [
            width,
            n,
          ]);
          device.queue.submit([encoder.finish()]);
          await read.mapAsync(GPUMapMode.READ);
          const raw = new Uint8Array(read.getMappedRange()),
            pixels = new Uint8Array(width * n * 4);
          for (let y = 0; y < n; y++)
            pixels.set(raw.subarray(y * stride, y * stride + width * 4), y * width * 4);
          if (format === 'bgra8unorm')
            for (let i = 0; i < pixels.length; i += 4)
              [pixels[i], pixels[i + 2]] = [pixels[i + 2], pixels[i]];
          return pixels;
        } finally {
          read.destroy();
        }
      },
      dispose: release,
    };
  } catch (e) {
    release();
    throw e;
  }
}
