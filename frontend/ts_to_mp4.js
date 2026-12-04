// Lightweight pure-JS MPEG-TS (H.264 + AAC) -> Standard Progressive (+faststart) MP4 remuxer
// + Client-side HLS playlist parser & WebCrypto AES-128-CBC decrypter.
// Produces standard non-fragmented ISO BMFF (ftyp + moov + mdat) for 100% iOS Photos & Files compatibility.

export class UnsupportedClientRemuxError extends Error {
  constructor(reason) {
    super(reason || "UNSUPPORTED_CLIENT_REMUX");
    this.name = "UnsupportedClientRemuxError";
  }
}

const ADTS_SAMPLE_RATES = [
  96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050,
  16000, 12000, 11025, 8000, 7350,
];

// --- Binary helpers ---
function concatU8(parts) {
  let total = 0;
  for (const p of parts) total += p.byteLength;
  const out = new Uint8Array(total);
  let off = 0;
  for (const p of parts) {
    out.set(p, off);
    off += p.byteLength;
  }
  return out;
}

function u32be(v) {
  const b = new Uint8Array(4);
  b[0] = (v >>> 24) & 0xff;
  b[1] = (v >>> 16) & 0xff;
  b[2] = (v >>> 8) & 0xff;
  b[3] = v & 0xff;
  return b;
}

function writeU16(buf, off, v) {
  buf[off] = (v >>> 8) & 0xff;
  buf[off + 1] = v & 0xff;
}

function writeU32(buf, off, v) {
  buf[off] = (v >>> 24) & 0xff;
  buf[off + 1] = (v >>> 16) & 0xff;
  buf[off + 2] = (v >>> 8) & 0xff;
  buf[off + 3] = v & 0xff;
}

function writeI32(buf, off, v) {
  writeU32(buf, off, v | 0);
}

function writeStr4(buf, off, str) {
  buf[off] = str.charCodeAt(0);
  buf[off + 1] = str.charCodeAt(1);
  buf[off + 2] = str.charCodeAt(2);
  buf[off + 3] = str.charCodeAt(3);
}

function box(type, ...payloads) {
  let size = 8;
  for (const p of payloads) size += p.byteLength;
  const out = new Uint8Array(size);
  writeU32(out, 0, size);
  writeStr4(out, 4, type);
  let off = 8;
  for (const p of payloads) {
    out.set(p, off);
    off += p.byteLength;
  }
  return out;
}

function fullBox(type, version, flags, ...payloads) {
  const head = new Uint8Array(4);
  head[0] = version & 0xff;
  head[1] = (flags >>> 16) & 0xff;
  head[2] = (flags >>> 8) & 0xff;
  head[3] = flags & 0xff;
  return box(type, head, ...payloads);
}

// --- H.264 SPS RBSP dimension parser (Exp-Golomb) ---
function removeEmulationPreventionBytes(nalu) {
  const out = new Uint8Array(nalu.byteLength);
  let j = 0;
  const len = nalu.byteLength;
  for (let i = 0; i < len; i++) {
    if (i + 2 < len && nalu[i] === 0 && nalu[i + 1] === 0 && nalu[i + 2] === 3) {
      out[j++] = 0;
      out[j++] = 0;
      i += 2;
    } else {
      out[j++] = nalu[i];
    }
  }
  return out.subarray(0, j);
}

class BitReader {
  constructor(data) {
    this.data = data;
    this.byteOff = 0;
    this.bitOff = 0;
  }
  readBits(n) {
    let val = 0;
    for (let i = 0; i < n; i++) {
      if (this.byteOff >= this.data.byteLength) return val;
      const bit = (this.data[this.byteOff] >>> (7 - this.bitOff)) & 1;
      val = (val << 1) | bit;
      this.bitOff++;
      if (this.bitOff === 8) {
        this.bitOff = 0;
        this.byteOff++;
      }
    }
    return val;
  }
  readUE() {
    let zeros = 0;
    while (this.byteOff < this.data.byteLength && this.readBits(1) === 0) {
      zeros++;
      if (zeros > 31) return 0;
    }
    if (zeros === 0) return 0;
    return (1 << zeros) - 1 + this.readBits(zeros);
  }
  readSE() {
    const ue = this.readUE();
    return ue & 1 ? (ue + 1) >>> 1 : -(ue >>> 1);
  }
}

function parseSpsDimensions(spsNalu) {
  try {
    const rbsp = removeEmulationPreventionBytes(spsNalu.subarray(1));
    const br = new BitReader(rbsp);
    const profileIdc = br.readBits(8);
    br.readBits(8); // constraint flags
    br.readBits(8); // level_idc
    br.readUE(); // seq_parameter_set_id

    let chromaFormatIdc = 1;
    let separateColourPlane = 0;
    if (
      [100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135].includes(profileIdc)
    ) {
      chromaFormatIdc = br.readUE();
      if (chromaFormatIdc === 3) separateColourPlane = br.readBits(1);
      br.readUE(); // bit_depth_luma_minus8
      br.readUE(); // bit_depth_chroma_minus8
      br.readBits(1); // qpprime_y_zero_transform_bypass_flag
      const seqScalingMatrixPresent = br.readBits(1);
      if (seqScalingMatrixPresent) {
        const count = chromaFormatIdc !== 3 ? 8 : 12;
        for (let i = 0; i < count; i++) {
          if (br.readBits(1)) {
            const sizeOfList = i < 6 ? 16 : 64;
            let lastScale = 8;
            let nextScale = 8;
            for (let j = 0; j < sizeOfList; j++) {
              if (nextScale !== 0) {
                nextScale = (lastScale + br.readSE() + 256) % 256;
              }
              lastScale = nextScale === 0 ? lastScale : nextScale;
            }
          }
        }
      }
    }

    br.readUE(); // log2_max_frame_num_minus4
    const picOrderCntType = br.readUE();
    if (picOrderCntType === 0) {
      br.readUE();
    } else if (picOrderCntType === 1) {
      br.readBits(1);
      br.readSE();
      br.readSE();
      const nRef = br.readUE();
      for (let i = 0; i < nRef; i++) br.readSE();
    }
    br.readUE(); // max_num_ref_frames
    br.readBits(1); // gaps_in_frame_num_value_allowed_flag

    const picWidthInMbsMinus1 = br.readUE();
    const picHeightInMapUnitsMinus1 = br.readUE();
    const frameMbsOnlyFlag = br.readBits(1);
    if (!frameMbsOnlyFlag) br.readBits(1);
    br.readBits(1); // direct_8x8_inference_flag

    let cropLeft = 0;
    let cropRight = 0;
    let cropTop = 0;
    let cropBottom = 0;
    if (br.readBits(1)) {
      cropLeft = br.readUE();
      cropRight = br.readUE();
      cropTop = br.readUE();
      cropBottom = br.readUE();
    }

    let cropUnitX = 1;
    let cropUnitY = 2 - frameMbsOnlyFlag;
    if (separateColourPlane === 0 && chromaFormatIdc !== 0) {
      cropUnitX = chromaFormatIdc === 3 ? 1 : 2;
      cropUnitY = (chromaFormatIdc === 1 ? 2 : 1) * (2 - frameMbsOnlyFlag);
    }

    const width = (picWidthInMbsMinus1 + 1) * 16 - (cropLeft + cropRight) * cropUnitX;
    const height =
      (2 - frameMbsOnlyFlag) * (picHeightInMapUnitsMinus1 + 1) * 16 -
      (cropTop + cropBottom) * cropUnitY;
    if (width >= 16 && height >= 16 && width <= 8192 && height <= 8192) {
      return { width, height };
    }
  } catch {
    // Fallback below
  }
  return { width: 1280, height: 720 };
}

// --- Annex-B NALU splitter ---
function splitAnnexBNalus(buf) {
  const nalus = [];
  const len = buf.byteLength;
  let i = 0;
  while (i < len) {
    // Find start code 00 00 01 or 00 00 00 01
    let startCodeLen = 0;
    while (i + 2 < len) {
      if (buf[i] === 0 && buf[i + 1] === 0) {
        if (buf[i + 2] === 1) {
          startCodeLen = 3;
          break;
        }
        if (i + 3 < len && buf[i + 2] === 0 && buf[i + 3] === 1) {
          startCodeLen = 4;
          break;
        }
      }
      i++;
    }
    if (!startCodeLen) break;
    const naluStart = i + startCodeLen;
    let next = naluStart;
    while (next + 2 < len) {
      if (
        buf[next] === 0 &&
        buf[next + 1] === 0 &&
        (buf[next + 2] === 1 || (next + 3 < len && buf[next + 2] === 0 && buf[next + 3] === 1))
      ) {
        break;
      }
      next++;
    }
    if (next + 2 >= len) next = len;
    if (next > naluStart) {
      nalus.push(buf.subarray(naluStart, next));
    }
    i = next;
  }
  return nalus;
}

// --- PES timestamp parser (33-bit 90 kHz) ---
function parsePesTimestamp(buf, off) {
  const b0 = buf[off];
  const b1 = buf[off + 1];
  const b2 = buf[off + 2];
  const b3 = buf[off + 3];
  const b4 = buf[off + 4];
  const high = ((b0 >>> 1) & 0x07) * 0x40000000; // bit 32..30 * 2^30
  const low =
    ((b1 << 22) | ((b2 & 0xfe) << 14) | (b3 << 7) | ((b4 & 0xfe) >>> 1)) >>> 0;
  return high + low;
}

function parsePesPacket(pesBytes) {
  if (pesBytes.byteLength < 9) return null;
  if (pesBytes[0] !== 0 || pesBytes[1] !== 0 || pesBytes[2] !== 1) return null;
  const ptsDtsFlags = (pesBytes[7] >>> 6) & 0x03;
  const headerDataLen = pesBytes[8];
  const payloadStart = 9 + headerDataLen;
  if (payloadStart > pesBytes.byteLength) return null;

  let pts = null;
  let dts = null;
  if (ptsDtsFlags === 2 && pesBytes.byteLength >= 14) {
    pts = parsePesTimestamp(pesBytes, 9);
    dts = pts;
  } else if (ptsDtsFlags === 3 && pesBytes.byteLength >= 19) {
    pts = parsePesTimestamp(pesBytes, 9);
    dts = parsePesTimestamp(pesBytes, 14);
  }
  return { pts, dts, payload: pesBytes.subarray(payloadStart) };
}

function findTsSyncOffset(data) {
  const len = data.byteLength;
  const maxScan = Math.min(len, 4096);
  for (let i = 0; i < maxScan; i++) {
    if (data[i] !== 0x47) continue;
    // Verify at least 2 more 188-byte spaced sync bytes if buffer is large enough
    if (i + 376 < len) {
      if (data[i + 188] === 0x47 && data[i + 376] === 0x47) return i;
    } else if (i + 188 < len) {
      if (data[i + 188] === 0x47) return i;
    } else {
      return i;
    }
  }
  return -1;
}

const BLOB_COMPACT_BYTES = 8 * 1024 * 1024;

// --- Standard ISO BMFF (+faststart) Remuxer ---
export class TsToMp4Remuxer {
  constructor({ useBlobChunks = false } = {}) {
    this.useBlobChunks = Boolean(useBlobChunks && typeof Blob !== "undefined");
    this.pmtPid = -1;
    this.videoPid = -1;
    this.audioPid = -1;

    this.spsList = [];
    this.ppsList = [];
    this.spsSet = new Set();
    this.ppsSet = new Set();
    this.videoWidth = 1280;
    this.videoHeight = 720;

    // Lightweight per-sample metadata only; actual bytes are compacted into 8 MB Blobs when enabled.
    // Video metadata: { size: number, dts: number, pts: number, isKey: boolean }
    this.videoSamples = [];
    // Audio metadata: { size: number, dts90k: number }
    this.audioSamples = [];
    this._videoChunks = [];
    this._videoPending = [];
    this._videoPendingBytes = 0;
    this._audioChunks = [];
    this._audioPending = [];
    this._audioPendingBytes = 0;

    this.audioConfig = null; // { objectType, freqIdx, sampleRate, channels }
    this.audioLeftover = null;

    this._pesBuffers = new Map();
    this._videoTsOffset = 0;
    this._lastRawVideoDts = null;
    this._lastVideoDelta = 3600; // default 25fps fallback (90000/25)
    this._audioTsOffset = 0;
    this._lastRawAudioDts = null;
  }

  _unwrapTs(rawTs, isVideo) {
    if (rawTs === null || rawTs === undefined) return null;
    const lastRaw = isVideo ? this._lastRawVideoDts : this._lastRawAudioDts;
    let offset = isVideo ? this._videoTsOffset : this._audioTsOffset;
    if (lastRaw !== null) {
      const diff = rawTs - lastRaw;
      // Handle 33-bit MPEG-TS wrap-around (2^33 = 8589934592) or backward discontinuity jump (> 2s)
      if (diff < -180000) {
        if (diff < -4294967296) {
          offset += 8589934592;
        } else {
          // Discontinuity reset (e.g. ad/segment reset to 0)
          const step = isVideo ? this._lastVideoDelta : 1920;
          offset += lastRaw + step - rawTs;
        }
      } else if (diff > 90000 * 30) {
        // Huge forward discontinuity jump (> 30s)
        const step = isVideo ? this._lastVideoDelta : 1920;
        offset += lastRaw + step - rawTs;
      } else if (isVideo && diff > 0 && diff < 90000) {
        this._lastVideoDelta = diff;
      }
    }
    if (isVideo) {
      this._lastRawVideoDts = rawTs;
      this._videoTsOffset = offset;
    } else {
      this._lastRawAudioDts = rawTs;
      this._audioTsOffset = offset;
    }
    return rawTs + offset;
  }

  _flushPes(pid) {
    const chunks = this._pesBuffers.get(pid);
    if (!chunks || chunks.length === 0) return;
    this._pesBuffers.set(pid, []);
    const pesBytes = chunks.length === 1 ? chunks[0] : concatU8(chunks);
    const parsed = parsePesPacket(pesBytes);
    if (!parsed || parsed.payload.byteLength === 0) return;

    if (pid === this.videoPid) {
      this._handleVideoPes(parsed);
    } else if (pid === this.audioPid) {
      this._handleAudioPes(parsed);
    }
  }

  _handleVideoPes(parsed) {
    const nalus = splitAnnexBNalus(parsed.payload);
    if (nalus.length === 0) return;

    const avccParts = [];
    let isKey = false;
    let hasVcl = false;

    for (const nalu of nalus) {
      if (nalu.byteLength === 0) continue;
      const nalType = nalu[0] & 0x1f;
      if (nalType === 7) {
        const key = Array.from(nalu).join(",");
        if (!this.spsSet.has(key)) {
          this.spsSet.add(key);
          const copy = new Uint8Array(nalu);
          this.spsList.push(copy);
          if (this.spsList.length === 1) {
            const dims = parseSpsDimensions(copy);
            this.videoWidth = dims.width;
            this.videoHeight = dims.height;
          }
        }
        continue;
      }
      if (nalType === 8) {
        const key = Array.from(nalu).join(",");
        if (!this.ppsSet.has(key)) {
          this.ppsSet.add(key);
          this.ppsList.push(new Uint8Array(nalu));
        }
        continue;
      }
      if (nalType === 9 || nalType === 12) continue; // AUD / filler
      if (nalType === 5) {
        isKey = true;
        hasVcl = true;
      } else if (nalType >= 1 && nalType <= 4) {
        hasVcl = true;
      }
      avccParts.push(u32be(nalu.byteLength), new Uint8Array(nalu));
    }

    if (!hasVcl || avccParts.length === 0) return;

    const rawDts = parsed.dts !== null ? parsed.dts : parsed.pts;
    const rawPts = parsed.pts !== null ? parsed.pts : rawDts;
    let dts = this._unwrapTs(rawDts, true);
    let pts = rawPts !== null && rawDts !== null ? dts + (rawPts - rawDts) : dts;
    if (dts === null) {
      const prev = this.videoSamples[this.videoSamples.length - 1];
      dts = prev ? prev.dts + this._lastVideoDelta : 0;
      pts = dts;
    }

    const sampleBytes = concatU8(avccParts);
    this.videoSamples.push({
      size: sampleBytes.byteLength,
      dts,
      pts,
      isKey,
    });
    this._videoPending.push(sampleBytes);
    this._videoPendingBytes += sampleBytes.byteLength;
    if (this.useBlobChunks && this._videoPendingBytes >= BLOB_COMPACT_BYTES) {
      this._videoChunks.push(new Blob(this._videoPending));
      this._videoPending = [];
      this._videoPendingBytes = 0;
    }
  }

  _handleAudioPes(parsed) {
    let buf = parsed.payload;
    if (this.audioLeftover && this.audioLeftover.byteLength > 0) {
      buf = concatU8([this.audioLeftover, buf]);
      this.audioLeftover = null;
    }
    const baseDts = this._unwrapTs(parsed.dts !== null ? parsed.dts : parsed.pts, false);
    let off = 0;
    const len = buf.byteLength;
    let frameIdx = 0;

    while (off + 7 <= len) {
      if (buf[off] !== 0xff || (buf[off + 1] & 0xf0) !== 0xf0) {
        off++;
        continue;
      }
      const protectionAbsent = buf[off + 1] & 0x01;
      const profile = (buf[off + 2] >>> 6) & 0x03;
      const freqIdx = (buf[off + 2] >>> 2) & 0x0f;
      const channels = ((buf[off + 2] & 0x01) << 2) | ((buf[off + 3] >>> 6) & 0x03);
      const frameLen =
        ((buf[off + 3] & 0x03) << 11) | (buf[off + 4] << 3) | ((buf[off + 5] >>> 5) & 0x07);
      const hdrLen = protectionAbsent ? 7 : 9;

      if (frameLen < hdrLen || freqIdx >= ADTS_SAMPLE_RATES.length) {
        off++;
        continue;
      }
      if (off + frameLen > len) {
        this.audioLeftover = new Uint8Array(buf.subarray(off));
        return;
      }

      if (!this.audioConfig) {
        const sampleRate = ADTS_SAMPLE_RATES[freqIdx];
        const ch = channels || 2;
        this.audioConfig = {
          objectType: profile + 1,
          freqIdx,
          sampleRate,
          channels: ch,
        };
      }

      const rawFrame = new Uint8Array(buf.subarray(off + hdrLen, off + frameLen));
      const frameDur90k = (1024 * 90000) / this.audioConfig.sampleRate;
      const dts90k =
        baseDts !== null
          ? baseDts + frameIdx * frameDur90k
          : this.audioSamples.length * frameDur90k;
      this.audioSamples.push({ size: rawFrame.byteLength, dts90k });
      this._audioPending.push(rawFrame);
      this._audioPendingBytes += rawFrame.byteLength;
      if (this.useBlobChunks && this._audioPendingBytes >= BLOB_COMPACT_BYTES) {
        this._audioChunks.push(new Blob(this._audioPending));
        this._audioPending = [];
        this._audioPendingBytes = 0;
      }
      off += frameLen;
      frameIdx++;
    }

    if (off < len) {
      this.audioLeftover = new Uint8Array(buf.subarray(off));
    }
  }

  _parsePat(payload) {
    if (payload.byteLength < 13) return;
    const ptr = payload[0];
    const start = 1 + ptr;
    if (start + 8 > payload.byteLength) return;
    const sectionLen = ((payload[start + 1] & 0x0f) << 8) | payload[start + 2];
    const end = Math.min(payload.byteLength, start + 3 + sectionLen - 4);
    for (let i = start + 8; i + 4 <= end; i += 4) {
      const progNum = (payload[i] << 8) | payload[i + 1];
      const pid = ((payload[i + 2] & 0x1f) << 8) | payload[i + 3];
      if (progNum !== 0) {
        this.pmtPid = pid;
        return;
      }
    }
  }

  _parsePmt(payload) {
    if (payload.byteLength < 17) return;
    const ptr = payload[0];
    const start = 1 + ptr;
    if (start + 12 > payload.byteLength) return;
    const sectionLen = ((payload[start + 1] & 0x0f) << 8) | payload[start + 2];
    const progInfoLen = ((payload[start + 10] & 0x0f) << 8) | payload[start + 11];
    const end = Math.min(payload.byteLength, start + 3 + sectionLen - 4);
    let i = start + 12 + progInfoLen;
    while (i + 5 <= end) {
      const streamType = payload[i];
      const elemPid = ((payload[i + 1] & 0x1f) << 8) | payload[i + 2];
      const esInfoLen = ((payload[i + 3] & 0x0f) << 8) | payload[i + 4];
      if (streamType === 0x1b) {
        this.videoPid = elemPid;
      } else if (streamType === 0x0f) {
        this.audioPid = elemPid;
      } else if (streamType === 0x24) {
        throw new UnsupportedClientRemuxError("HEVC_UNSUPPORTED");
      } else if (streamType === 0x03 || streamType === 0x04) {
        throw new UnsupportedClientRemuxError("MP3_AUDIO_UNSUPPORTED");
      }
      i += 5 + esInfoLen;
    }
  }

  pushSegment(segmentBytes) {
    const syncOff = findTsSyncOffset(segmentBytes);
    if (syncOff < 0) {
      throw new UnsupportedClientRemuxError("NOT_MPEGTS_SEGMENT");
    }

    const len = segmentBytes.byteLength;
    for (let pos = syncOff; pos + 188 <= len; pos += 188) {
      if (segmentBytes[pos] !== 0x47) {
        const resync = findTsSyncOffset(segmentBytes.subarray(pos));
        if (resync < 0) break;
        pos += resync;
        if (pos + 188 > len) break;
      }
      const pusi = (segmentBytes[pos + 1] & 0x40) !== 0;
      const pid = ((segmentBytes[pos + 1] & 0x1f) << 8) | segmentBytes[pos + 2];
      const afc = (segmentBytes[pos + 3] >>> 4) & 0x03;
      if ((afc & 0x01) === 0) continue; // No payload

      let payloadOff = pos + 4;
      if (afc & 0x02) {
        const adaptLen = segmentBytes[payloadOff];
        payloadOff += 1 + adaptLen;
      }
      if (payloadOff >= pos + 188) continue;
      const payload = segmentBytes.subarray(payloadOff, pos + 188);

      if (pid === 0) {
        if (pusi) this._parsePat(payload);
      } else if (pid === this.pmtPid && this.pmtPid > 0) {
        if (pusi) this._parsePmt(payload);
      } else if (pid === this.videoPid || pid === this.audioPid) {
        if (pusi) {
          this._flushPes(pid);
        }
        let list = this._pesBuffers.get(pid);
        if (!list) {
          list = [];
          this._pesBuffers.set(pid, list);
        }
        list.push(new Uint8Array(payload));
      }
    }

    // Flush PES packets at segment boundary so segment memory is freed immediately.
    if (this.videoPid > 0) this._flushPes(this.videoPid);
    if (this.audioPid > 0) this._flushPes(this.audioPid);
  }

  _buildAvcC() {
    const sps = this.spsList[0];
    const pps = this.ppsList[0];
    if (!sps || !pps || sps.byteLength < 4) {
      throw new UnsupportedClientRemuxError("MISSING_H264_SPS_PPS");
    }
    const parts = [
      new Uint8Array([
        1, // configurationVersion
        sps[1], // AVCProfileIndication
        sps[2], // profile_compatibility
        sps[3], // AVCLevelIndication
        0xff, // 4-byte NALU lengthSizeMinusOne = 3
        0xe0 | (this.spsList.length & 0x1f),
      ]),
    ];
    for (const s of this.spsList) {
      const lenB = new Uint8Array(2);
      writeU16(lenB, 0, s.byteLength);
      parts.push(lenB, s);
    }
    parts.push(new Uint8Array([this.ppsList.length & 0xff]));
    for (const p of this.ppsList) {
      const lenB = new Uint8Array(2);
      writeU16(lenB, 0, p.byteLength);
      parts.push(lenB, p);
    }
    return box("avcC", concatU8(parts));
  }

  _buildEsds() {
    const { objectType, freqIdx, channels } = this.audioConfig;
    const asc0 = ((objectType & 0x1f) << 3) | ((freqIdx & 0x0e) >>> 1);
    const asc1 = ((freqIdx & 0x01) << 7) | ((channels & 0x0f) << 3);
    const payload = new Uint8Array([
      0x03, 0x19, // ES_DescrTag, len 25
      0x00, 0x02, // ES_ID = 2
      0x00, // flags
      0x04, 0x11, // DecoderConfigDescrTag, len 17
      0x40, // objectTypeIndication: MPEG-4 Audio
      0x15, // streamType: Audio
      0x00, 0x00, 0x00, // bufferSizeDB
      0x00, 0x01, 0xf4, 0x00, // maxBitrate (128000)
      0x00, 0x01, 0xf4, 0x00, // avgBitrate
      0x05, 0x02, // DecSpecificInfoTag, len 2
      asc0, asc1,
      0x06, 0x01, 0x02, // SLConfigDescrTag
    ]);
    return fullBox("esds", 0, 0, payload);
  }

  _buildStts(deltas) {
    const entries = [];
    for (const d of deltas) {
      const safeD = Math.max(1, Math.round(d));
      if (entries.length > 0 && entries[entries.length - 1][1] === safeD) {
        entries[entries.length - 1][0]++;
      } else {
        entries.push([1, safeD]);
      }
    }
    const buf = new Uint8Array(4 + entries.length * 8);
    writeU32(buf, 0, entries.length);
    for (let i = 0; i < entries.length; i++) {
      writeU32(buf, 4 + i * 8, entries[i][0]);
      writeU32(buf, 8 + i * 8, entries[i][1]);
    }
    return fullBox("stts", 0, 0, buf);
  }

  _buildCtts(offsets) {
    let hasNonZero = false;
    let minOff = 0;
    for (const o of offsets) {
      if (o !== 0) hasNonZero = true;
      if (o < minOff) minOff = o;
    }
    if (!hasNonZero) return null;

    // Shift by -minOff so all offsets are non-negative (ctts version 0: universal Apple QuickTime support).
    const shift = minOff < 0 ? -minOff : 0;
    const entries = [];
    for (const o of offsets) {
      const val = Math.round(o + shift);
      if (entries.length > 0 && entries[entries.length - 1][1] === val) {
        entries[entries.length - 1][0]++;
      } else {
        entries.push([1, val]);
      }
    }
    const buf = new Uint8Array(4 + entries.length * 8);
    writeU32(buf, 0, entries.length);
    for (let i = 0; i < entries.length; i++) {
      writeU32(buf, 4 + i * 8, entries[i][0]);
      writeU32(buf, 8 + i * 8, entries[i][1]);
    }
    return fullBox("ctts", 0, 0, buf);
  }

  _buildStss(samples) {
    const keys = [];
    for (let i = 0; i < samples.length; i++) {
      if (samples[i].isKey) keys.push(i + 1);
    }
    if (keys.length === 0) keys.push(1);
    const buf = new Uint8Array(4 + keys.length * 4);
    writeU32(buf, 0, keys.length);
    for (let i = 0; i < keys.length; i++) {
      writeU32(buf, 4 + i * 4, keys[i]);
    }
    return fullBox("stss", 0, 0, buf);
  }

  _buildStsc(sampleCount) {
    // 1 chunk per sample (or 1 single contiguous chunk per track -> tiny 28-byte stsc + 20-byte stco!)
    const buf = new Uint8Array(4 + 12);
    writeU32(buf, 0, 1); // entry_count = 1
    writeU32(buf, 4, 1); // first_chunk = 1
    writeU32(buf, 8, sampleCount); // samples_per_chunk = all samples in track
    writeU32(buf, 12, 1); // sample_description_index = 1
    return fullBox("stsc", 0, 0, buf);
  }

  _buildStsz(samples) {
    const buf = new Uint8Array(8 + samples.length * 4);
    writeU32(buf, 0, 0); // variable sample size
    writeU32(buf, 4, samples.length);
    for (let i = 0; i < samples.length; i++) {
      writeU32(buf, 8 + i * 4, samples[i].size);
    }
    return fullBox("stsz", 0, 0, buf);
  }

  _buildStco(offsetVal) {
    const buf = new Uint8Array(8);
    writeU32(buf, 0, 1); // 1 contiguous chunk per track
    writeU32(buf, 4, offsetVal);
    return fullBox("stco", 0, 0, buf);
  }

  _buildDinf() {
    const urlBox = fullBox("url ", 0, 1);
    const drefHeader = new Uint8Array(4);
    writeU32(drefHeader, 0, 1);
    return box("dinf", fullBox("dref", 0, 0, drefHeader, urlBox));
  }

  _buildHdlr(handlerType, name) {
    const nameBytes = new TextEncoder().encode(name + "\0");
    const buf = new Uint8Array(20 + nameBytes.byteLength);
    writeStr4(buf, 4, handlerType);
    buf.set(nameBytes, 20);
    return fullBox("hdlr", 0, 0, buf);
  }

  _buildVideoTrak(videoDeltas, videoCttsOffsets, videoDuration90k, movieDurationMs, chunkOffset) {
    const tkhd = new Uint8Array(80);
    writeU32(tkhd, 8, 1); // track_id = 1
    writeU32(tkhd, 16, movieDurationMs);
    // identity matrix at offset 36
    writeU32(tkhd, 36, 0x00010000);
    writeU32(tkhd, 52, 0x00010000);
    writeU32(tkhd, 68, 0x40000000);
    writeU32(tkhd, 72, (this.videoWidth << 16) >>> 0);
    writeU32(tkhd, 76, (this.videoHeight << 16) >>> 0);

    const mdhd = new Uint8Array(20);
    writeU32(mdhd, 8, 90000); // timescale
    writeU32(mdhd, 12, videoDuration90k);
    writeU16(mdhd, 16, 0x55c4); // und

    const avc1Body = new Uint8Array(78);
    writeU16(avc1Body, 6, 1); // data_reference_index
    writeU16(avc1Body, 24, this.videoWidth);
    writeU16(avc1Body, 26, this.videoHeight);
    writeU32(avc1Body, 28, 0x00480000); // horizresolution 72dpi
    writeU32(avc1Body, 32, 0x00480000); // vertresolution 72dpi
    writeU16(avc1Body, 40, 1); // frame_count
    writeU16(avc1Body, 74, 0x0018); // depth
    writeU16(avc1Body, 76, 0xffff); // pre_defined = -1
    const avc1 = box("avc1", avc1Body, this._buildAvcC());

    const stsdHead = new Uint8Array(4);
    writeU32(stsdHead, 0, 1);
    const stsd = fullBox("stsd", 0, 0, stsdHead, avc1);

    const stblChildren = [
      stsd,
      this._buildStts(videoDeltas),
      this._buildStss(this.videoSamples),
    ];
    const ctts = this._buildCtts(videoCttsOffsets);
    if (ctts) stblChildren.push(ctts);
    stblChildren.push(
      this._buildStsc(this.videoSamples.length),
      this._buildStsz(this.videoSamples),
      this._buildStco(chunkOffset)
    );

    const vmhd = fullBox("vmhd", 0, 1, new Uint8Array(8));
    const minf = box("minf", vmhd, this._buildDinf(), box("stbl", ...stblChildren));
    const mdia = box(
      "mdia",
      fullBox("mdhd", 0, 0, mdhd),
      this._buildHdlr("vide", "VideoHandler"),
      minf
    );
    return box("trak", fullBox("tkhd", 0, 3, tkhd), mdia);
  }

  _buildAudioTrak(audioDeltas, audioDurationUnits, movieDurationMs, chunkOffset) {
    const { sampleRate, channels } = this.audioConfig;
    const tkhd = new Uint8Array(80);
    writeU32(tkhd, 8, 2); // track_id = 2
    writeU32(tkhd, 16, movieDurationMs);
    writeU16(tkhd, 32, 0x0100); // volume 1.0
    writeU32(tkhd, 36, 0x00010000);
    writeU32(tkhd, 52, 0x00010000);
    writeU32(tkhd, 68, 0x40000000);

    const mdhd = new Uint8Array(20);
    writeU32(mdhd, 8, sampleRate);
    writeU32(mdhd, 12, audioDurationUnits);
    writeU16(mdhd, 16, 0x55c4);

    const mp4aBody = new Uint8Array(28);
    writeU16(mp4aBody, 6, 1); // data_reference_index
    writeU16(mp4aBody, 16, channels);
    writeU16(mp4aBody, 18, 16); // sampleSize
    writeU32(mp4aBody, 24, (sampleRate << 16) >>> 0);
    const mp4a = box("mp4a", mp4aBody, this._buildEsds());

    const stsdHead = new Uint8Array(4);
    writeU32(stsdHead, 0, 1);
    const stsd = fullBox("stsd", 0, 0, stsdHead, mp4a);

    const stbl = box(
      "stbl",
      stsd,
      this._buildStts(audioDeltas),
      this._buildStsc(this.audioSamples.length),
      this._buildStsz(this.audioSamples),
      this._buildStco(chunkOffset)
    );
    const smhd = fullBox("smhd", 0, 0, new Uint8Array(4));
    const minf = box("minf", smhd, this._buildDinf(), stbl);
    const mdia = box(
      "mdia",
      fullBox("mdhd", 0, 0, mdhd),
      this._buildHdlr("soun", "SoundHandler"),
      minf
    );
    return box("trak", fullBox("tkhd", 0, 3, tkhd), mdia);
  }

  _buildMvhd(movieDurationMs, nextTrackId) {
    const body = new Uint8Array(96);
    writeU32(body, 8, 1000); // timescale = 1000 (ms)
    writeU32(body, 12, movieDurationMs);
    writeU32(body, 16, 0x00010000); // rate 1.0
    writeU16(body, 20, 0x0100); // volume 1.0
    writeU32(body, 32, 0x00010000);
    writeU32(body, 48, 0x00010000);
    writeU32(body, 64, 0x40000000);
    writeU32(body, 92, nextTrackId);
    return fullBox("mvhd", 0, 0, body);
  }

  /**
   * Build final progressive (+faststart) MP4 byte parts without copying media frame buffers.
   * Returns an array of Uint8Arrays ready for `new File(parts, filename, { type: "video/mp4" })`.
   */
  buildMp4Parts() {
    if (this.videoSamples.length === 0 || this.spsList.length === 0 || this.ppsList.length === 0) {
      throw new UnsupportedClientRemuxError("NO_H264_VIDEO_FRAMES");
    }

    // Compute strictly positive per-frame DTS deltas and CTS offsets.
    const vSamples = this.videoSamples;
    const videoDeltas = new Array(vSamples.length);
    const videoCtts = new Array(vSamples.length);
    let fallbackDelta = this._lastVideoDelta || 3600;
    for (let i = 0; i < vSamples.length - 1; i++) {
      let d = vSamples[i + 1].dts - vSamples[i].dts;
      if (d <= 0 || d > 90000) d = fallbackDelta;
      else fallbackDelta = d;
      videoDeltas[i] = d;
      videoCtts[i] = vSamples[i].pts - vSamples[i].dts;
    }
    videoDeltas[vSamples.length - 1] = fallbackDelta;
    videoCtts[vSamples.length - 1] =
      vSamples[vSamples.length - 1].pts - vSamples[vSamples.length - 1].dts;

    let videoDuration90k = 0;
    let videoBytesTotal = 0;
    for (let i = 0; i < vSamples.length; i++) {
      videoDuration90k += Math.max(1, Math.round(videoDeltas[i]));
      videoBytesTotal += vSamples[i].size;
    }

    const hasAudio = Boolean(this.audioConfig && this.audioSamples.length > 0);
    let audioDeltas = [];
    let audioDurationUnits = 0;
    let audioBytesTotal = 0;
    if (hasAudio) {
      audioDeltas = new Array(this.audioSamples.length).fill(1024);
      audioDurationUnits = this.audioSamples.length * 1024;
      for (const s of this.audioSamples) audioBytesTotal += s.size;
    }

    const videoMs = Math.round((videoDuration90k / 90000) * 1000);
    const audioMs = hasAudio
      ? Math.round((audioDurationUnits / this.audioConfig.sampleRate) * 1000)
      : 0;
    const movieDurationMs = Math.max(1, videoMs, audioMs);

    const mdatPayloadSize = videoBytesTotal + audioBytesTotal;
    if (mdatPayloadSize + 64 * 1024 * 1024 > 0xffffffff) {
      throw new UnsupportedClientRemuxError("OVER_4GB_MP4");
    }

    const ftypBody = new Uint8Array(24);
    writeStr4(ftypBody, 0, "isom");
    writeU32(ftypBody, 4, 512);
    writeStr4(ftypBody, 8, "isom");
    writeStr4(ftypBody, 12, "iso2");
    writeStr4(ftypBody, 16, "avc1");
    writeStr4(ftypBody, 20, "mp41");
    const ftyp = box("ftyp", ftypBody);

    const buildMoov = (vOff, aOff) => {
      const mvhd = this._buildMvhd(movieDurationMs, hasAudio ? 3 : 2);
      const vTrak = this._buildVideoTrak(videoDeltas, videoCtts, videoDuration90k, movieDurationMs, vOff);
      if (!hasAudio) return box("moov", mvhd, vTrak);
      const aTrak = this._buildAudioTrak(audioDeltas, audioDurationUnits, movieDurationMs, aOff);
      return box("moov", mvhd, vTrak, aTrak);
    };

    // Pass 1: measure exact moov size
    const dummyMoov = buildMoov(0, 0);
    const mdatDataStart = ftyp.byteLength + dummyMoov.byteLength + 8;
    const videoChunkOffset = mdatDataStart;
    const audioChunkOffset = mdatDataStart + videoBytesTotal;

    // Pass 2: write final moov with exact stco offsets (+faststart!)
    const moov = buildMoov(videoChunkOffset, audioChunkOffset);

    const mdatHeader = new Uint8Array(8);
    writeU32(mdatHeader, 0, 8 + mdatPayloadSize);
    writeStr4(mdatHeader, 4, "mdat");

    const parts = [ftyp, moov, mdatHeader];
    for (const b of this._videoChunks) parts.push(b);
    if (this._videoPending.length > 0) {
      if (this.useBlobChunks) {
        parts.push(new Blob(this._videoPending));
      } else {
        for (const u of this._videoPending) parts.push(u);
      }
    }
    if (hasAudio) {
      for (const b of this._audioChunks) parts.push(b);
      if (this._audioPending.length > 0) {
        if (this.useBlobChunks) {
          parts.push(new Blob(this._audioPending));
        } else {
          for (const u of this._audioPending) parts.push(u);
        }
      }
    }

    // Release internal references to minimize peak memory.
    this.videoSamples = [];
    this.audioSamples = [];
    this._videoChunks = [];
    this._videoPending = [];
    this._videoPendingBytes = 0;
    this._audioChunks = [];
    this._audioPending = [];
    this._audioPendingBytes = 0;
    this._pesBuffers.clear();
    return parts;
  }
}

// --- Client-side HLS Playlist Parser & WebCrypto AES-128 Decrypter ---
export function pickMasterVariantUrl(m3u8Text, baseUrl) {
  const lines = m3u8Text
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
  if (!lines.some((l) => l.startsWith("#EXT-X-STREAM-INF"))) {
    return { variantUrl: null, hasSeparateAudio: false };
  }
  const hasSeparateAudio = lines.some(
    (l) => l.startsWith("#EXT-X-MEDIA") && l.includes("TYPE=AUDIO") && l.includes("URI=")
  );
  if (hasSeparateAudio) {
    return { variantUrl: null, hasSeparateAudio: true };
  }

  let bestBw = -1;
  let bestUrl = null;
  let pendingBw = null;
  for (const ln of lines) {
    if (ln.startsWith("#EXT-X-STREAM-INF")) {
      const m = ln.match(/BANDWIDTH=(\d+)/);
      pendingBw = m ? Number(m[1]) : 0;
      continue;
    }
    if (pendingBw !== null && !ln.startsWith("#")) {
      if (pendingBw >= bestBw) {
        bestBw = pendingBw;
        bestUrl = new URL(ln, baseUrl).href;
      }
      pendingBw = null;
    }
  }
  return { variantUrl: bestUrl, hasSeparateAudio: false };
}

function parseHexIv(hexStr) {
  const clean = hexStr.replace(/^0x/i, "").padStart(32, "0");
  const out = new Uint8Array(16);
  for (let i = 0; i < 16; i++) {
    out[i] = parseInt(clean.slice(i * 2, i * 2 + 2), 16);
  }
  return out;
}

function sequenceToIv(seqNum) {
  const iv = new Uint8Array(16);
  let n = BigInt(seqNum);
  for (let i = 15; i >= 0; i--) {
    iv[i] = Number(n & 0xffn);
    n >>= 8n;
  }
  return iv;
}

export function parseMediaPlaylistClient(m3u8Text, baseUrl) {
  const lines = m3u8Text
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
  if (!lines.length || !lines.slice(0, 3).some((l) => l.startsWith("#EXTM3U"))) {
    throw new UnsupportedClientRemuxError("INVALID_M3U8");
  }

  let mediaSeq = 0;
  let currentKey = null; // { url, ivBytes | null }
  const segments = [];

  for (const ln of lines) {
    if (ln.startsWith("#EXT-X-BYTERANGE") || ln.startsWith("#EXT-X-MAP")) {
      throw new UnsupportedClientRemuxError("UNSUPPORTED_HLS_DIRECTIVE");
    }
    if (ln.startsWith("#EXT-X-MEDIA-SEQUENCE:")) {
      mediaSeq = Number(ln.split(":")[1]) || 0;
      continue;
    }
    if (ln.startsWith("#EXT-X-KEY:")) {
      const methodM = ln.match(/METHOD=([A-Za-z0-9_-]+)/);
      const method = methodM ? methodM[1].toUpperCase() : "NONE";
      if (method === "NONE") {
        currentKey = null;
        continue;
      }
      if (method !== "AES-128") {
        throw new UnsupportedClientRemuxError(`UNSUPPORTED_KEY_${method}`);
      }
      const uriM = ln.match(/URI="([^"]+)"/);
      if (!uriM) throw new UnsupportedClientRemuxError("MISSING_KEY_URI");
      const ivM = ln.match(/IV=(0x[0-9a-fA-F]+)/i);
      currentKey = {
        url: new URL(uriM[1], baseUrl).href,
        ivBytes: ivM ? parseHexIv(ivM[1]) : null,
      };
      continue;
    }
    if (ln.startsWith("#")) continue;

    const absUrl = new URL(ln, baseUrl).href;
    const pathLower = new URL(absUrl).pathname.toLowerCase();
    if (pathLower.endsWith(".m4s") || pathLower.endsWith(".mp4") || pathLower.endsWith(".aac")) {
      throw new UnsupportedClientRemuxError("NON_TS_SEGMENT");
    }
    const seq = mediaSeq + segments.length;
    segments.push({
      index: segments.length,
      url: absUrl,
      keyUrl: currentKey ? currentKey.url : null,
      iv: currentKey ? currentKey.ivBytes || sequenceToIv(seq) : null,
    });
  }

  if (!segments.length) {
    throw new UnsupportedClientRemuxError("EMPTY_M3U8");
  }
  return segments;
}

export async function decryptAes128Cbc(cipherBytes, cryptoKey, ivBytes) {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) {
    throw new UnsupportedClientRemuxError("NO_WEBCRYPTO");
  }
  const plainBuf = await subtle.decrypt(
    { name: "AES-CBC", iv: ivBytes },
    cryptoKey,
    cipherBytes
  );
  return new Uint8Array(plainBuf);
}

export async function importAes128Key(rawKeyBytes) {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) {
    throw new UnsupportedClientRemuxError("NO_WEBCRYPTO");
  }
  return subtle.importKey("raw", rawKeyBytes, { name: "AES-CBC" }, false, ["decrypt"]);
}
