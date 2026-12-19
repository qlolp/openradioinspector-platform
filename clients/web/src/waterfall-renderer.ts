import type { DisplaySweep } from './types';
import { waterfallPixels, type FrequencyRange } from './spectrum-view';
import { isSwiftShaderContext } from './graphics-policy';

interface WaterfallUniforms {
  history: WebGLUniformLocation | null;
  head: WebGLUniformLocation | null;
  rows: WebGLUniformLocation | null;
  viewLow: WebGLUniformLocation | null;
  viewHigh: WebGLUniformLocation | null;
}

// A fixed ring texture receives incremental rows during live streaming.
// Fast pan/zoom updates GPU UV uniforms at zero upload cost, while settled zoom
// reprojects the ring texture directly from source points across the zoomed band
// so narrow peaks stay crisp at 10x-100x magnification.
export class WaterfallRenderer {
  private gl: WebGL2RenderingContext | null;
  private texture: WebGLTexture | null = null;
  private program: WebGLProgram | null = null;
  private vertexArray: WebGLVertexArrayObject | null = null;
  private uniforms: WaterfallUniforms = {
    history: null,
    head: null,
    rows: null,
    viewLow: null,
    viewHigh: null,
  };
  private row = 0;
  private count = 0;
  private last = '';
  private fallback: CanvasRenderingContext2D;
  private offscreen: HTMLCanvasElement;
  private offscreenCtx: CanvasRenderingContext2D;
  private height = 256;
  private viewLowNorm = 0;
  private viewHighNorm = 1;
  private dataBand?: FrequencyRange;
  private bakedBand?: FrequencyRange;
  constructor(
    private canvas: HTMLCanvasElement,
    fallbackCanvas: HTMLCanvasElement,
    private report: (mode: string) => void,
    private band?: FrequencyRange,
    private width = 1024,
  ) {
    this.gl = canvas.getContext('webgl2', {
      alpha: false,
      antialias: false,
      preserveDrawingBuffer: false,
    });
    canvas.width = fallbackCanvas.width = this.width;
    canvas.height = fallbackCanvas.height = this.height;
    this.fallback = fallbackCanvas.getContext('2d')!;
    const candidate =
      typeof document !== 'undefined' && typeof this.fallback?.clearRect === 'function'
        ? document.createElement('canvas')
        : null;
    const candidateCtx = candidate?.getContext('2d') ?? null;
    if (candidate && candidateCtx) {
      candidate.width = this.width;
      candidate.height = this.height;
      this.offscreen = candidate;
      this.offscreenCtx = candidateCtx;
    } else {
      this.offscreen = fallbackCanvas;
      this.offscreenCtx = this.fallback;
    }
    this.dataBand = band;
    this.bakedBand = band;
    this.initialize();
  }
  initialize() {
    const gl = this.gl;
    if (!gl || gl.isContextLost()) {
      this.report('Canvas fallback');
      return;
    }
    if (isSwiftShaderContext(gl)) {
      this.program = null;
      this.report('Canvas fallback');
      return;
    }
    const shader = (kind: number, source: string) => {
      const result = gl.createShader(kind)!;
      gl.shaderSource(result, source);
      gl.compileShader(result);
      if (!gl.getShaderParameter(result, gl.COMPILE_STATUS))
        throw Error('Waterfall shader unavailable');
      return result;
    };
    try {
      const vs = shader(
        gl.VERTEX_SHADER,
        '#version 300 es\nprecision highp float;out vec2 uv;void main(){vec2 p=vec2((gl_VertexID<<1)&2,gl_VertexID&2);uv=p;gl_Position=vec4(p*2.-1.,0.,1.);}',
      );
      const fs = shader(
        gl.FRAGMENT_SHADER,
        '#version 300 es\nprecision highp float;uniform sampler2D history;uniform int head;uniform int rows;uniform float viewLow;uniform float viewHigh;in vec2 uv;out vec4 color;void main(){int age=int((1.-uv.y)*256.);if(age>=rows){color=vec4(.035,.055,.085,1.);return;}int y=(head-1-age+256)%256;float u=clamp(mix(viewLow,viewHigh,uv.x),0.,1.);int w=textureSize(history,0).x;color=texelFetch(history,ivec2(clamp(int(u*float(w)),0,w-1),y),0);}',
      );
      this.program = gl.createProgram()!;
      gl.attachShader(this.program, vs);
      gl.attachShader(this.program, fs);
      gl.linkProgram(this.program);
      gl.deleteShader(vs);
      gl.deleteShader(fs);
      if (!gl.getProgramParameter(this.program, gl.LINK_STATUS))
        throw Error('Waterfall program unavailable');
      this.uniforms = {
        history: gl.getUniformLocation(this.program, 'history'),
        head: gl.getUniformLocation(this.program, 'head'),
        rows: gl.getUniformLocation(this.program, 'rows'),
        viewLow: gl.getUniformLocation(this.program, 'viewLow'),
        viewHigh: gl.getUniformLocation(this.program, 'viewHigh'),
      };
      this.texture = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, this.texture);
      gl.texStorage2D(gl.TEXTURE_2D, 1, gl.RGBA8, this.width, this.height);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
      this.vertexArray = gl.createVertexArray();
      this.row = 0;
      this.count = 0;
      this.last = '';
      this.report('WebGL2 · incremental rows');
    } catch {
      this.gl = null;
      this.report('Canvas fallback');
    }
  }
  private activeRasterBand(): FrequencyRange | undefined {
    return this.bakedBand ?? this.band ?? this.dataBand;
  }
  private computeNormalizedView(view?: FrequencyRange): [number, number] {
    const base = this.activeRasterBand();
    if (!view || !base || base.high <= base.low) return [0, 1];
    const span = base.high - base.low;
    const low = Math.max(0, Math.min(1, (view.low - base.low) / span));
    const high = Math.max(low + 1e-6, Math.min(1, (view.high - base.low) / span));
    return [low, high];
  }
  private presentCanvas() {
    if (!this.fallback || !this.offscreen || this.offscreen === this.fallback.canvas) return;
    const sx = this.viewLowNorm * this.width;
    const sw = Math.max(1, (this.viewHighNorm - this.viewLowNorm) * this.width);
    if (typeof this.fallback.clearRect === 'function') {
      this.fallback.imageSmoothingEnabled = false;
      this.fallback.clearRect(0, 0, this.width, this.height);
    }
    this.fallback.drawImage(this.offscreen, sx, 0, sw, this.height, 0, 0, this.width, this.height);
  }
  private renderGL(gl: WebGL2RenderingContext) {
    if (!this.program) return;
    gl.viewport(0, 0, this.width, this.height);
    gl.useProgram(this.program);
    gl.bindVertexArray(this.vertexArray);
    gl.bindTexture(gl.TEXTURE_2D, this.texture);
    gl.uniform1i(this.uniforms.history, 0);
    gl.uniform1i(this.uniforms.head, this.row);
    gl.uniform1i(this.uniforms.rows, this.count);
    gl.uniform1f(this.uniforms.viewLow, this.viewLowNorm);
    gl.uniform1f(this.uniforms.viewHigh, this.viewHighNorm);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
  }
  /** Zero-upload horizontal zoom/pan synchronized with the Spectrum viewport. */
  setView(view?: FrequencyRange) {
    const [low, high] = this.computeNormalizedView(view);
    if (low === this.viewLowNorm && high === this.viewHighNorm) return;
    this.viewLowNorm = low;
    this.viewHighNorm = high;
    const gl = this.gl && this.program && !this.gl.isContextLost() ? this.gl : null;
    if (gl) {
      this.renderGL(gl);
    } else {
      this.presentCanvas();
    }
  }
  /**
   * Re-rasterizes retained rows directly from source bins into the full 1024-texel width
   * whenever the settled viewport zooms in or pans outside the previously baked window.
   */
  reproject(rows: DisplaySweep[], view?: FrequencyRange) {
    if (!rows.length) return;
    const full = this.band ?? this.dataBand;
    const target = view && view.high > view.low ? view : full;
    if (!target || target.high <= target.low) return;
    const current = this.bakedBand;
    if (current) {
      const currentSpan = Math.max(1, current.high - current.low);
      const targetSpan = Math.max(1, target.high - target.low);
      const ratio = currentSpan / targetSpan;
      const inside = target.low >= current.low - 1 && target.high <= current.high + 1;
      if (inside && ratio >= 0.98 && ratio <= 1.25) {
        this.setView(target);
        return;
      }
    }
    this.bakedBand = { low: target.low, high: target.high };
    this.last = '';
    this.row = 0;
    this.count = 0;
    this.update(rows, target);
  }
  lost(rows: DisplaySweep[]) {
    this.report('Canvas fallback · graphics context lost');
    this.last = '';
    this.update(rows);
  }
  restore() {
    this.initialize();
  }
  update(rows: DisplaySweep[], view?: FrequencyRange) {
    if (rows.length > this.height) rows = rows.slice(-this.height);
    const newest = rows.at(-1);
    if (!this.band && newest && newest.frequencies_hz.length >= 2) {
      this.dataBand = {
        low: newest.frequencies_hz[0],
        high: newest.frequencies_hz.at(-1)!,
      };
    }
    if (!this.bakedBand) {
      this.bakedBand = this.band ?? this.dataBand;
    }
    if (view !== undefined) {
      const [low, high] = this.computeNormalizedView(view);
      this.viewLowNorm = low;
      this.viewHighNorm = high;
    }
    let lastIndex = rows.length - 1;
    while (lastIndex >= 0 && rows[lastIndex].id !== this.last) lastIndex--;
    const reset = lastIndex < 0;
    if (reset) {
      this.last = '';
      this.row = this.count = 0;
    }
    const pending = rows.slice(lastIndex + 1);
    const gl = this.gl && this.program && !this.gl.isContextLost() ? this.gl : null;
    const targetCtx = this.offscreenCtx;
    const stripHeight = reset ? this.height : pending.length;
    const rasterBand = this.activeRasterBand();
    let strip =
      !gl && stripHeight > 1 ? new Uint8ClampedArray(this.width * stripHeight * 4) : undefined;
    for (let index = 0; index < pending.length; index++) {
      const sweep = pending[index],
        pixels = waterfallPixels(sweep, this.width, rasterBand);
      if (gl) {
        gl.bindTexture(gl.TEXTURE_2D, this.texture);
        gl.texSubImage2D(
          gl.TEXTURE_2D,
          0,
          0,
          this.row,
          this.width,
          1,
          gl.RGBA,
          gl.UNSIGNED_BYTE,
          pixels,
        );
      } else if (strip) strip.set(pixels, (pending.length - 1 - index) * this.width * 4);
      else strip = new Uint8ClampedArray(pixels.buffer);
      this.row = (this.row + 1) % this.height;
      this.count = Math.min(this.height, this.count + 1);
      this.last = sweep.id;
    }
    if (strip && targetCtx) {
      if (!reset) targetCtx.drawImage(targetCtx.canvas, 0, stripHeight);
      targetCtx.putImageData(new ImageData(strip, this.width, stripHeight), 0, 0);
      this.presentCanvas();
    } else if (!gl) {
      this.presentCanvas();
    }
    if (gl && this.program) {
      this.renderGL(gl);
    }
  }
  get newestId() {
    return this.last;
  }
  dispose() {
    const gl = this.gl;
    if (!gl) return;
    if (this.texture) gl.deleteTexture(this.texture);
    if (this.program) gl.deleteProgram(this.program);
    if (this.vertexArray) gl.deleteVertexArray(this.vertexArray);
    this.texture = this.program = this.vertexArray = null;
  }
}
