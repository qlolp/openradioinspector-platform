import type { DisplaySweep } from '../types';
import { waterfallPixels, type FrequencyRange } from '../spectrum-view';

let ctx: OffscreenCanvasRenderingContext2D;
let newestId = '';
self.onmessage = ({
  data,
}: MessageEvent<{
  canvas?: OffscreenCanvas;
  band: FrequencyRange;
  rows: DisplaySweep[];
  probe?: number;
}>) => {
  try {
    if (data.canvas) {
      ctx = data.canvas.getContext('2d')!;
      if (!ctx) throw Error('OffscreenCanvas 2D unavailable');
      data.canvas.addEventListener('contextlost', () =>
        self.postMessage({ error: 'worker canvas context lost' }),
      );
    }
    if (data.probe) {
      const pixels = ctx.getImageData(0, 0, ctx.canvas.width, data.probe).data;
      self.postMessage({ pixels }, { transfer: [pixels.buffer] });
      return;
    }
    for (const row of data.rows) {
      const pixels = waterfallPixels(row, ctx.canvas.width, data.band);
      ctx.drawImage(ctx.canvas, 0, 1);
      ctx.putImageData(
        new ImageData(new Uint8ClampedArray(pixels.buffer), ctx.canvas.width, 1),
        0,
        0,
      );
      newestId = row.id;
    }
    self.postMessage({ newestId });
  } catch (reason) {
    self.postMessage({ error: String(reason) });
  }
};
