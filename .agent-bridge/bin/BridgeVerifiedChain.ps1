#requires -Version 5.1
<#
.SYNOPSIS
    Shared fail-closed rolling-segment chain verifier for PowerShell 5.1 and 7 Bridge consumers.

.DESCRIPTION
    Dot-source safe: defines only types and functions with zero top-level filesystem,
    environment, or output side effects. Shared by BridgeReplyIndex.ps1 and
    Restore-BridgeSpool.ps1 so every PowerShell consumer validates the exact
    WD_BRIDGE_EXPECTED_HISTORY chain pin exported by BridgeCodeContext.ps1:

        wd-history-chain-v1-<sealed>-<head>|<file_identity>|<offset>|<prefix_sha256>

    Holds FileShare.Read (writer/rename/delete-denying) single-link leases on
    events.chain.json and every listed archive/<sha256>.jsonl segment, verifies
    strict canonical ASCII wd.bridge-segment-chain.v1 metadata and chain links,
    rejects events.seal-intent.json, events.generation.json, .part files, orphan
    segments, unreset active duplicates, rotation (v1 manifest lacks successor
    active identity), and any prefix/segment mutation before and after reads.
#>

Set-StrictMode -Version Latest

if (-not (Get-Command -Name Open-BridgeLogReadStream -ErrorAction SilentlyContinue)) {
    $bridgeReaderCandidate = Join-Path $PSScriptRoot 'BridgeLogReader.ps1'
    if (-not (Test-Path -LiteralPath $bridgeReaderCandidate -PathType Leaf)) {
        throw 'BridgeVerifiedChain.ps1 requires BridgeLogReader.ps1 alongside it or already dot-sourced'
    }
    . $bridgeReaderCandidate
}

if (-not ('WaggleDance.BridgeVerifiedChainV1.ChainVerifier' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace WaggleDance.BridgeVerifiedChainV1
{
    public sealed class VerifiedChainEntry
    {
        public int Index;
        public string Sha256;
        public string Chain;
        public long Bytes;
        public long Rows;
        public string FirstTsUtc;
        public string LastTsUtc;
    }

    public sealed class VerifiedChainManifest
    {
        public string Schema;
        public string Head;
        public long TotalBytes;
        public long TotalRows;
        public string ManifestSha256;
        public VerifiedChainEntry[] Entries;
    }

    public sealed class VerifiedActiveScan
    {
        public string CombinedPrefixSha256;
        public string ActiveRangeSha256;
        public long ActiveObservedLength;
    }

    [StructLayout(LayoutKind.Sequential)]
    internal struct Win32FileTime
    {
        public uint Low;
        public uint High;
    }

    [StructLayout(LayoutKind.Sequential)]
    internal struct Win32ByHandleFileInfo
    {
        public uint Attributes;
        public Win32FileTime CreationTime;
        public Win32FileTime LastAccessTime;
        public Win32FileTime LastWriteTime;
        public uint VolumeSerialNumber;
        public uint FileSizeHigh;
        public uint FileSizeLow;
        public uint NumberOfLinks;
        public uint FileIndexHigh;
        public uint FileIndexLow;
    }

    public static class ChainVerifier
    {
        public const int MaxManifestBytes = 1048576;
        public const int MaxEntries = 4096;
        public const int MaxTimeChars = 64;
        public const long MaxSegmentBytes = 1073741824L;
        public const long MaxLauncherPinOffsetBytes = 671088640L;
        private const uint FileAttributeDirectory = 0x10u;
        private const uint FileAttributeReparsePoint = 0x400u;

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetFileInformationByHandle(
            SafeFileHandle file,
            out Win32ByHandleFileInfo information);

        public static void AssertPlainSingleLinkHandle(SafeFileHandle handle, string label)
        {
            if (handle == null || handle.IsInvalid || handle.IsClosed)
            {
                throw new InvalidOperationException("Bridge chain handle is closed: " + label);
            }
            if (Environment.OSVersion.Platform == PlatformID.Win32NT)
            {
                Win32ByHandleFileInfo info;
                if (!GetFileInformationByHandle(handle, out info))
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error());
                }
                if ((info.Attributes & FileAttributeReparsePoint) != 0)
                {
                    throw new InvalidOperationException("Bridge chain file is a reparse point: " + label);
                }
                if ((info.Attributes & FileAttributeDirectory) != 0)
                {
                    throw new InvalidOperationException("Bridge chain file is a directory: " + label);
                }
                if (info.NumberOfLinks != 1u)
                {
                    throw new InvalidOperationException("Bridge chain file has multiple hard links: " + label);
                }
            }
        }

        public static string Sha256HexLower(byte[] data)
        {
            using (SHA256 sha = SHA256.Create())
            {
                return ToLowerHex(sha.ComputeHash(data));
            }
        }

        public static string ComputeChainLink(string previousChain, string segmentSha256)
        {
            if (!IsLowerHex64(segmentSha256))
            {
                throw new InvalidOperationException("Chain segment digest must be 64 lower-case hex characters");
            }
            string prefix;
            if (previousChain == null)
            {
                prefix = "wd-chain-v1";
            }
            else if (IsLowerHex64(previousChain))
            {
                prefix = previousChain;
            }
            else
            {
                throw new InvalidOperationException("Previous chain digest must be 64 lower-case hex characters");
            }
            byte[] payload = Encoding.ASCII.GetBytes(prefix + "\n" + segmentSha256);
            return Sha256HexLower(payload);
        }

        public static bool IsLowerHex64(string value)
        {
            if (value == null || value.Length != 64)
            {
                return false;
            }
            for (int i = 0; i < 64; i++)
            {
                char c = value[i];
                bool ok = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
                if (!ok)
                {
                    return false;
                }
            }
            return true;
        }

        public static byte[] ReadBoundedStreamExact(FileStream stream, int maxBytes, string label)
        {
            if (stream == null)
            {
                throw new ArgumentNullException("stream");
            }
            long length = stream.Length;
            if (length <= 0 || length > maxBytes)
            {
                throw new InvalidOperationException("Bridge chain file size out of bounds: " + label);
            }
            stream.Seek(0L, SeekOrigin.Begin);
            byte[] buffer = new byte[(int)length];
            int offset = 0;
            while (offset < buffer.Length)
            {
                int read = stream.Read(buffer, offset, buffer.Length - offset);
                if (read <= 0)
                {
                    throw new InvalidOperationException("Bridge chain file truncated during read: " + label);
                }
                offset += read;
            }
            int extra = stream.ReadByte();
            if (extra != -1 || stream.Length != length)
            {
                throw new InvalidOperationException("Bridge chain file grew during read: " + label);
            }
            return buffer;
        }

        public static VerifiedChainManifest ParseAndVerifyManifest(byte[] raw)
        {
            if (raw == null || raw.Length == 0 || raw.Length > MaxManifestBytes)
            {
                throw new InvalidOperationException("Chain manifest is empty or exceeds bound");
            }
            for (int i = 0; i < raw.Length; i++)
            {
                if (raw[i] > 0x7F)
                {
                    throw new InvalidOperationException("Chain manifest contains non-ASCII bytes");
                }
            }
            string text = Encoding.ASCII.GetString(raw);
            StrictJsonParser parser = new StrictJsonParser(text);
            Dictionary<string, object> root = parser.ParseRootObject();
            if (root.Count != 5 ||
                !root.ContainsKey("schema") ||
                !root.ContainsKey("entries") ||
                !root.ContainsKey("head") ||
                !root.ContainsKey("total_bytes") ||
                !root.ContainsKey("total_rows"))
            {
                throw new InvalidOperationException("Chain manifest has missing or unknown fields");
            }
            string schema = root["schema"] as string;
            if (!string.Equals(schema, "wd.bridge-segment-chain.v1", StringComparison.Ordinal))
            {
                throw new InvalidOperationException("Unknown chain manifest schema");
            }
            List<object> rawEntries = root["entries"] as List<object>;
            if (rawEntries == null || rawEntries.Count < 1 || rawEntries.Count > MaxEntries)
            {
                throw new InvalidOperationException("Chain manifest must list 1..4096 entries");
            }
            string head = root["head"] as string;
            if (!IsLowerHex64(head))
            {
                throw new InvalidOperationException("Chain manifest head digest is malformed");
            }
            if (!(root["total_bytes"] is long) || !(root["total_rows"] is long))
            {
                throw new InvalidOperationException("Chain manifest totals must be integers");
            }
            long declaredTotalBytes = (long)root["total_bytes"];
            long declaredTotalRows = (long)root["total_rows"];

            VerifiedChainEntry[] entries = new VerifiedChainEntry[rawEntries.Count];
            HashSet<string> seenSha = new HashSet<string>(StringComparer.Ordinal);
            string previous = null;
            long sumBytes = 0L;
            long sumRows = 0L;

            for (int i = 0; i < rawEntries.Count; i++)
            {
                Dictionary<string, object> item = rawEntries[i] as Dictionary<string, object>;
                if (item == null || item.Count != 6 ||
                    !item.ContainsKey("sha256") ||
                    !item.ContainsKey("bytes") ||
                    !item.ContainsKey("rows") ||
                    !item.ContainsKey("first_ts_utc") ||
                    !item.ContainsKey("last_ts_utc") ||
                    !item.ContainsKey("chain"))
                {
                    throw new InvalidOperationException("Chain manifest entry has missing or unknown fields");
                }
                string segSha = item["sha256"] as string;
                string segChain = item["chain"] as string;
                if (!IsLowerHex64(segSha) || !IsLowerHex64(segChain))
                {
                    throw new InvalidOperationException("Chain manifest entry digest is malformed");
                }
                if (!(item["bytes"] is long) || !(item["rows"] is long))
                {
                    throw new InvalidOperationException("Chain manifest entry counts must be integers");
                }
                long segBytes = (long)item["bytes"];
                long segRows = (long)item["rows"];
                if (segBytes <= 0L || segBytes > MaxSegmentBytes || segRows <= 0L || segRows > segBytes)
                {
                    throw new InvalidOperationException("Chain manifest entry size or row count out of bounds");
                }
                string firstTs = ValidateTimestampField(item["first_ts_utc"]);
                string lastTs = ValidateTimestampField(item["last_ts_utc"]);
                if (!seenSha.Add(segSha))
                {
                    throw new InvalidOperationException("Chain manifest lists duplicate segment digest");
                }
                previous = ComputeChainLink(previous, segSha);
                if (!string.Equals(segChain, previous, StringComparison.Ordinal))
                {
                    throw new InvalidOperationException("Chain manifest link does not recompute");
                }
                sumBytes = checked(sumBytes + segBytes);
                sumRows = checked(sumRows + segRows);

                VerifiedChainEntry entry = new VerifiedChainEntry();
                entry.Index = i;
                entry.Sha256 = segSha;
                entry.Chain = segChain;
                entry.Bytes = segBytes;
                entry.Rows = segRows;
                entry.FirstTsUtc = firstTs;
                entry.LastTsUtc = lastTs;
                entries[i] = entry;
            }

            if (!string.Equals(head, previous, StringComparison.Ordinal))
            {
                throw new InvalidOperationException("Chain manifest head does not match newest link");
            }
            if (declaredTotalBytes != sumBytes || declaredTotalRows != sumRows)
            {
                throw new InvalidOperationException("Chain manifest totals do not match entries");
            }

            byte[] canonical = DumpCanonicalManifest(entries, head, sumBytes, sumRows);
            if (!BytesEqual(raw, canonical))
            {
                throw new InvalidOperationException("Chain manifest is not in canonical byte form");
            }

            VerifiedChainManifest manifest = new VerifiedChainManifest();
            manifest.Schema = schema;
            manifest.Head = head;
            manifest.TotalBytes = sumBytes;
            manifest.TotalRows = sumRows;
            manifest.ManifestSha256 = Sha256HexLower(raw);
            manifest.Entries = entries;
            return manifest;
        }

        public static VerifiedActiveScan VerifySegmentsAndActivePrefix(
            FileStream[] segmentStreams,
            VerifiedChainEntry[] entries,
            FileStream activeStream,
            long activePrefixLength,
            string expectedCombinedPrefixSha256,
            long requiredActiveHashLength)
        {
            if (segmentStreams == null || entries == null || segmentStreams.Length != entries.Length || entries.Length < 1)
            {
                throw new InvalidOperationException("Invalid segment stream set for chain verification");
            }
            if (activeStream == null || activePrefixLength < 0L || !IsLowerHex64(expectedCombinedPrefixSha256))
            {
                throw new InvalidOperationException("Invalid active prefix parameters for chain verification");
            }

            byte[] buffer = new byte[1048576];
            byte[] empty = new byte[0];

            using (SHA256 combinedSha = SHA256.Create())
            {
                for (int i = 0; i < entries.Length; i++)
                {
                    VerifiedChainEntry entry = entries[i];
                    FileStream segStream = segmentStreams[i];
                    AssertPlainSingleLinkHandle(segStream.SafeFileHandle, entry.Sha256 + ".jsonl");
                    if (segStream.Length != entry.Bytes)
                    {
                        throw new InvalidOperationException("Sealed segment size mismatch: " + entry.Sha256);
                    }
                    segStream.Seek(0L, SeekOrigin.Begin);
                    long remaining = entry.Bytes;
                    long lfCount = 0L;
                    byte lastByte = 0;

                    using (SHA256 segSha = SHA256.Create())
                    {
                        while (remaining > 0L)
                        {
                            int want = (int)Math.Min((long)buffer.Length, remaining);
                            int read = segStream.Read(buffer, 0, want);
                            if (read <= 0)
                            {
                                throw new InvalidOperationException("Short read on sealed segment: " + entry.Sha256);
                            }
                            for (int b = 0; b < read; b++)
                            {
                                if (buffer[b] == 10)
                                {
                                    lfCount++;
                                }
                            }
                            lastByte = buffer[read - 1];
                            segSha.TransformBlock(buffer, 0, read, null, 0);
                            combinedSha.TransformBlock(buffer, 0, read, null, 0);
                            remaining -= read;
                        }
                        segSha.TransformFinalBlock(empty, 0, 0);
                        string actualSegSha = ToLowerHex(segSha.Hash);
                        if (!string.Equals(actualSegSha, entry.Sha256, StringComparison.Ordinal))
                        {
                            throw new InvalidOperationException("Sealed segment SHA-256 mismatch: " + entry.Sha256);
                        }
                    }

                    if (lastByte != 10 || lfCount != entry.Rows || segStream.Length != entry.Bytes)
                    {
                        throw new InvalidOperationException("Sealed segment row count or LF boundary mismatch: " + entry.Sha256);
                    }
                }

                AssertPlainSingleLinkHandle(activeStream.SafeFileHandle, "events.jsonl");
                long observedActiveLength = activeStream.Length;
                long minRequired = activePrefixLength;
                if (requiredActiveHashLength > minRequired)
                {
                    minRequired = requiredActiveHashLength;
                }
                if (observedActiveLength < minRequired)
                {
                    throw new InvalidOperationException("Active events.jsonl is shorter than the pinned or required prefix");
                }

                VerifiedChainEntry newest = entries[entries.Length - 1];
                long unresetProbeLen = (observedActiveLength >= newest.Bytes) ? newest.Bytes : 0L;
                long scanLen = minRequired;
                if (unresetProbeLen > scanLen)
                {
                    scanLen = unresetProbeLen;
                }

                string activeRangeHex = null;
                SHA256 activeRangeSha = (requiredActiveHashLength >= 0L) ? SHA256.Create() : null;
                SHA256 unresetSha = (unresetProbeLen > 0L) ? SHA256.Create() : null;
                try
                {
                    activeStream.Seek(0L, SeekOrigin.Begin);
                    long pos = 0L;
                    byte prefixLastByte = 10;

                    while (pos < scanLen)
                    {
                        int want = (int)Math.Min((long)buffer.Length, scanLen - pos);
                        int read = activeStream.Read(buffer, 0, want);
                        if (read <= 0)
                        {
                            throw new InvalidOperationException("Active events.jsonl truncated during chain verification");
                        }

                        if (pos < activePrefixLength)
                        {
                            int take = (int)Math.Min((long)read, activePrefixLength - pos);
                            combinedSha.TransformBlock(buffer, 0, take, null, 0);
                            if (pos + take == activePrefixLength)
                            {
                                prefixLastByte = buffer[take - 1];
                            }
                        }

                        if (unresetSha != null && pos < unresetProbeLen)
                        {
                            int takeNew = (int)Math.Min((long)read, unresetProbeLen - pos);
                            unresetSha.TransformBlock(buffer, 0, takeNew, null, 0);
                        }

                        if (activeRangeSha != null && pos < requiredActiveHashLength)
                        {
                            int takeRange = (int)Math.Min((long)read, requiredActiveHashLength - pos);
                            activeRangeSha.TransformBlock(buffer, 0, takeRange, null, 0);
                        }

                        pos += read;
                    }

                    if (activePrefixLength > 0L && prefixLastByte != 10)
                    {
                        throw new InvalidOperationException("Pinned active prefix does not end on LF");
                    }

                    if (unresetSha != null)
                    {
                        unresetSha.TransformFinalBlock(empty, 0, 0);
                        string probeHex = ToLowerHex(unresetSha.Hash);
                        if (string.Equals(probeHex, newest.Sha256, StringComparison.Ordinal))
                        {
                            throw new InvalidOperationException("Unreset active events.jsonl duplicates newest sealed segment");
                        }
                    }

                    if (activeRangeSha != null)
                    {
                        activeRangeSha.TransformFinalBlock(empty, 0, 0);
                        activeRangeHex = ToLowerHex(activeRangeSha.Hash);
                    }

                    if (activeStream.Length < observedActiveLength)
                    {
                        throw new InvalidOperationException("Active events.jsonl shrank during chain verification");
                    }
                }
                finally
                {
                    if (activeRangeSha != null)
                    {
                        activeRangeSha.Dispose();
                    }
                    if (unresetSha != null)
                    {
                        unresetSha.Dispose();
                    }
                }

                combinedSha.TransformFinalBlock(empty, 0, 0);
                string combinedHex = ToLowerHex(combinedSha.Hash);
                if (!string.Equals(combinedHex, expectedCombinedPrefixSha256, StringComparison.Ordinal))
                {
                    throw new InvalidOperationException("Combined chain prefix SHA-256 differs from WD_BRIDGE_EXPECTED_HISTORY");
                }

                VerifiedActiveScan result = new VerifiedActiveScan();
                result.CombinedPrefixSha256 = combinedHex;
                result.ActiveRangeSha256 = activeRangeHex;
                result.ActiveObservedLength = observedActiveLength;
                return result;
            }
        }

        public static byte[] ReadVerifiedSegmentBytes(FileStream segStream, VerifiedChainEntry entry)
        {
            if (segStream == null || entry == null)
            {
                throw new ArgumentNullException("segStream");
            }
            AssertPlainSingleLinkHandle(segStream.SafeFileHandle, entry.Sha256 + ".jsonl");
            if (entry.Bytes <= 0L || entry.Bytes > MaxSegmentBytes || segStream.Length != entry.Bytes)
            {
                throw new InvalidOperationException("Sealed segment length changed: " + entry.Sha256);
            }
            byte[] data = new byte[(int)entry.Bytes];
            segStream.Seek(0L, SeekOrigin.Begin);
            int offset = 0;
            while (offset < data.Length)
            {
                int read = segStream.Read(data, offset, data.Length - offset);
                if (read <= 0)
                {
                    throw new InvalidOperationException("Short read on sealed segment: " + entry.Sha256);
                }
                offset += read;
            }
            long lfCount = 0L;
            for (int i = 0; i < data.Length; i++)
            {
                if (data[i] == 10)
                {
                    lfCount++;
                }
            }
            if (data[data.Length - 1] != 10 || lfCount != entry.Rows || segStream.Length != entry.Bytes)
            {
                throw new InvalidOperationException("Sealed segment row count mismatch on read: " + entry.Sha256);
            }
            string actualSha = Sha256HexLower(data);
            if (!string.Equals(actualSha, entry.Sha256, StringComparison.Ordinal))
            {
                throw new InvalidOperationException("Sealed segment digest mismatch on read: " + entry.Sha256);
            }
            return data;
        }

        private static string ValidateTimestampField(object value)
        {
            if (value == null)
            {
                return null;
            }
            string text = value as string;
            if (text == null || text.Length > MaxTimeChars)
            {
                throw new InvalidOperationException("Chain manifest entry timestamp is malformed");
            }
            for (int i = 0; i < text.Length; i++)
            {
                if (text[i] > 0x7F)
                {
                    throw new InvalidOperationException("Chain manifest entry timestamp is non-ASCII");
                }
            }
            return text;
        }

        private static byte[] DumpCanonicalManifest(VerifiedChainEntry[] entries, string head, long totalBytes, long totalRows)
        {
            StringBuilder sb = new StringBuilder();
            sb.Append("{\"entries\":[");
            for (int i = 0; i < entries.Length; i++)
            {
                if (i > 0)
                {
                    sb.Append(',');
                }
                VerifiedChainEntry e = entries[i];
                sb.Append("{\"bytes\":");
                sb.Append(e.Bytes.ToString(CultureInfo.InvariantCulture));
                sb.Append(",\"chain\":");
                AppendJsonAsciiString(sb, e.Chain);
                sb.Append(",\"first_ts_utc\":");
                AppendJsonNullableAsciiString(sb, e.FirstTsUtc);
                sb.Append(",\"last_ts_utc\":");
                AppendJsonNullableAsciiString(sb, e.LastTsUtc);
                sb.Append(",\"rows\":");
                sb.Append(e.Rows.ToString(CultureInfo.InvariantCulture));
                sb.Append(",\"sha256\":");
                AppendJsonAsciiString(sb, e.Sha256);
                sb.Append('}');
            }
            sb.Append("],\"head\":");
            AppendJsonAsciiString(sb, head);
            sb.Append(",\"schema\":\"wd.bridge-segment-chain.v1\",\"total_bytes\":");
            sb.Append(totalBytes.ToString(CultureInfo.InvariantCulture));
            sb.Append(",\"total_rows\":");
            sb.Append(totalRows.ToString(CultureInfo.InvariantCulture));
            sb.Append("}\n");
            return Encoding.ASCII.GetBytes(sb.ToString());
        }

        private static void AppendJsonNullableAsciiString(StringBuilder sb, string value)
        {
            if (value == null)
            {
                sb.Append("null");
                return;
            }
            AppendJsonAsciiString(sb, value);
        }

        private static void AppendJsonAsciiString(StringBuilder sb, string value)
        {
            sb.Append('"');
            for (int i = 0; i < value.Length; i++)
            {
                char c = value[i];
                switch (c)
                {
                    case '"': sb.Append("\\\""); break;
                    case '\\': sb.Append("\\\\"); break;
                    case '\b': sb.Append("\\b"); break;
                    case '\f': sb.Append("\\f"); break;
                    case '\n': sb.Append("\\n"); break;
                    case '\r': sb.Append("\\r"); break;
                    case '\t': sb.Append("\\t"); break;
                    default:
                        if (c < 0x20 || c == 0x7F)
                        {
                            sb.Append("\\u");
                            sb.Append(((int)c).ToString("x4", CultureInfo.InvariantCulture));
                        }
                        else
                        {
                            sb.Append(c);
                        }
                        break;
                }
            }
            sb.Append('"');
        }

        private static bool BytesEqual(byte[] left, byte[] right)
        {
            if (left.Length != right.Length)
            {
                return false;
            }
            for (int i = 0; i < left.Length; i++)
            {
                if (left[i] != right[i])
                {
                    return false;
                }
            }
            return true;
        }

        private static string ToLowerHex(byte[] hash)
        {
            char[] chars = new char[hash.Length * 2];
            const string hex = "0123456789abcdef";
            for (int i = 0; i < hash.Length; i++)
            {
                byte b = hash[i];
                chars[i * 2] = hex[b >> 4];
                chars[i * 2 + 1] = hex[b & 0x0F];
            }
            return new string(chars);
        }

        private sealed class StrictJsonParser
        {
            private readonly string _text;
            private int _pos;

            public StrictJsonParser(string text)
            {
                _text = text;
                _pos = 0;
            }

            public Dictionary<string, object> ParseRootObject()
            {
                SkipWs();
                object val = ParseValue(0);
                SkipWs();
                if (_pos != _text.Length)
                {
                    throw new InvalidOperationException("Trailing data in chain manifest");
                }
                Dictionary<string, object> obj = val as Dictionary<string, object>;
                if (obj == null)
                {
                    throw new InvalidOperationException("Chain manifest root must be a JSON object");
                }
                return obj;
            }

            private object ParseValue(int depth)
            {
                if (depth > 16 || _pos >= _text.Length)
                {
                    throw new InvalidOperationException("Invalid chain manifest JSON structure");
                }
                char c = _text[_pos];
                if (c == '{') return ParseObject(depth + 1);
                if (c == '[') return ParseArray(depth + 1);
                if (c == '"') return ParseString();
                if (c == 'n') { ExpectLiteral("null"); return null; }
                if (c == 't') { ExpectLiteral("true"); return true; }
                if (c == 'f') { ExpectLiteral("false"); return false; }
                if (c == '-' || (c >= '0' && c <= '9')) return ParseInteger();
                throw new InvalidOperationException("Unexpected token in chain manifest JSON");
            }

            private Dictionary<string, object> ParseObject(int depth)
            {
                _pos++;
                SkipWs();
                Dictionary<string, object> dict = new Dictionary<string, object>(StringComparer.Ordinal);
                if (_pos < _text.Length && _text[_pos] == '}')
                {
                    _pos++;
                    return dict;
                }
                while (true)
                {
                    SkipWs();
                    if (_pos >= _text.Length || _text[_pos] != '"')
                    {
                        throw new InvalidOperationException("Expected string key in chain manifest JSON");
                    }
                    string key = ParseString();
                    if (dict.ContainsKey(key))
                    {
                        throw new InvalidOperationException("Duplicate key in chain manifest JSON: " + key);
                    }
                    SkipWs();
                    if (_pos >= _text.Length || _text[_pos] != ':')
                    {
                        throw new InvalidOperationException("Expected ':' in chain manifest JSON");
                    }
                    _pos++;
                    SkipWs();
                    object val = ParseValue(depth);
                    dict.Add(key, val);
                    SkipWs();
                    if (_pos < _text.Length && _text[_pos] == '}')
                    {
                        _pos++;
                        return dict;
                    }
                    if (_pos >= _text.Length || _text[_pos] != ',')
                    {
                        throw new InvalidOperationException("Expected ',' or '}' in chain manifest JSON");
                    }
                    _pos++;
                }
            }

            private List<object> ParseArray(int depth)
            {
                _pos++;
                SkipWs();
                List<object> list = new List<object>();
                if (_pos < _text.Length && _text[_pos] == ']')
                {
                    _pos++;
                    return list;
                }
                while (true)
                {
                    SkipWs();
                    list.Add(ParseValue(depth));
                    SkipWs();
                    if (_pos < _text.Length && _text[_pos] == ']')
                    {
                        _pos++;
                        return list;
                    }
                    if (_pos >= _text.Length || _text[_pos] != ',')
                    {
                        throw new InvalidOperationException("Expected ',' or ']' in chain manifest JSON");
                    }
                    _pos++;
                }
            }

            private string ParseString()
            {
                _pos++;
                StringBuilder sb = new StringBuilder();
                while (_pos < _text.Length)
                {
                    char c = _text[_pos++];
                    if (c == '"')
                    {
                        return sb.ToString();
                    }
                    if (c < 0x20)
                    {
                        throw new InvalidOperationException("Unescaped control character in chain manifest JSON");
                    }
                    if (c == '\\')
                    {
                        if (_pos >= _text.Length)
                        {
                            throw new InvalidOperationException("Unterminated escape in chain manifest JSON");
                        }
                        char esc = _text[_pos++];
                        switch (esc)
                        {
                            case '"': sb.Append('"'); break;
                            case '\\': sb.Append('\\'); break;
                            case '/': sb.Append('/'); break;
                            case 'b': sb.Append('\b'); break;
                            case 'f': sb.Append('\f'); break;
                            case 'n': sb.Append('\n'); break;
                            case 'r': sb.Append('\r'); break;
                            case 't': sb.Append('\t'); break;
                            case 'u':
                                if (_pos + 4 > _text.Length)
                                {
                                    throw new InvalidOperationException("Short unicode escape in chain manifest JSON");
                                }
                                string hex = _text.Substring(_pos, 4);
                                int code;
                                if (!int.TryParse(hex, NumberStyles.AllowHexSpecifier, CultureInfo.InvariantCulture, out code) ||
                                    (code >= 0xD800 && code <= 0xDFFF) || code > 0x7F)
                                {
                                    throw new InvalidOperationException("Invalid unicode escape in ASCII chain manifest JSON");
                                }
                                _pos += 4;
                                sb.Append((char)code);
                                break;
                            default:
                                throw new InvalidOperationException("Invalid escape in chain manifest JSON");
                        }
                    }
                    else
                    {
                        sb.Append(c);
                    }
                }
                throw new InvalidOperationException("Unterminated string in chain manifest JSON");
            }

            private long ParseInteger()
            {
                int start = _pos;
                if (_text[_pos] == '-')
                {
                    _pos++;
                }
                if (_pos >= _text.Length || _text[_pos] < '0' || _text[_pos] > '9')
                {
                    throw new InvalidOperationException("Invalid number in chain manifest JSON");
                }
                if (_text[_pos] == '0')
                {
                    _pos++;
                    if (_pos < _text.Length && _text[_pos] >= '0' && _text[_pos] <= '9')
                    {
                        throw new InvalidOperationException("Leading zero in chain manifest JSON");
                    }
                }
                else
                {
                    while (_pos < _text.Length && _text[_pos] >= '0' && _text[_pos] <= '9')
                    {
                        _pos++;
                    }
                }
                if (_pos < _text.Length && (_text[_pos] == '.' || _text[_pos] == 'e' || _text[_pos] == 'E'))
                {
                    throw new InvalidOperationException("Fractional or exponential number in chain manifest JSON");
                }
                long value;
                if (!long.TryParse(_text.Substring(start, _pos - start), NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out value))
                {
                    throw new InvalidOperationException("Integer overflow in chain manifest JSON");
                }
                return value;
            }

            private void ExpectLiteral(string literal)
            {
                if (_pos + literal.Length > _text.Length ||
                    !string.Equals(_text.Substring(_pos, literal.Length), literal, StringComparison.Ordinal))
                {
                    throw new InvalidOperationException("Invalid literal in chain manifest JSON");
                }
                _pos += literal.Length;
            }

            private void SkipWs()
            {
                while (_pos < _text.Length)
                {
                    char c = _text[_pos];
                    if (c == ' ' || c == '\t' || c == '\r' || c == '\n')
                    {
                        _pos++;
                    }
                    else
                    {
                        break;
                    }
                }
            }
        }
    }
}
'@
}

$script:BridgeChainPinPattern = '\A(wd-history-chain-v1-([1-9][0-9]{0,8})-([0-9a-f]{64}))\|(windows-v1:[0-9a-f]{8}:[0-9a-f]{16}|posix-v1:[0-9a-f]{1,16}:[0-9a-f]{1,16})\|([1-9][0-9]{0,8})\|([0-9a-f]{64})\z'

function ConvertFrom-BridgeChainHistoryPin {
    param([AllowNull()] [AllowEmptyString()] [string] $Pin)

    if ([string]::IsNullOrEmpty($Pin)) {
        throw 'Chain history pin is empty; pending/answered cannot be inferred'
    }
    $match = [regex]::Match($Pin, $script:BridgeChainPinPattern)
    if (-not $match.Success) {
        throw 'Chain history pin grammar is invalid; pending/answered cannot be inferred'
    }
    $sealedBytes = [int64]$match.Groups[2].Value
    $offset = [int64]$match.Groups[5].Value
    if (
        $sealedBytes -lt 1L -or
        $offset -lt $sealedBytes -or
        $offset -gt [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::MaxLauncherPinOffsetBytes
    ) {
        throw 'Chain history pin bounds differ; pending/answered cannot be inferred'
    }
    return [pscustomobject]@{
        PSTypeName         = 'WaggleDance.BridgeChainHistoryPin'
        Pin                = $Pin
        Generation         = $match.Groups[1].Value
        SealedBytes        = $sealedBytes
        HeadChainDigest    = $match.Groups[3].Value
        FileIdentity       = $match.Groups[4].Value
        Offset             = $offset
        PrefixSha256       = $match.Groups[6].Value
        ActivePrefixLength = ($offset - $sealedBytes)
    }
}

function Test-BridgeChainHistoryPin {
    param([AllowNull()] [AllowEmptyString()] [string] $Pin)

    if ([string]::IsNullOrEmpty($Pin)) { return $false }
    $match = [regex]::Match($Pin, $script:BridgeChainPinPattern)
    if (-not $match.Success) { return $false }
    $sealedBytes = 0L
    $offset = 0L
    if (-not [int64]::TryParse($match.Groups[2].Value, [ref]$sealedBytes)) { return $false }
    if (-not [int64]::TryParse($match.Groups[5].Value, [ref]$offset)) { return $false }
    return [bool](
        $sealedBytes -ge 1L -and
        $offset -ge $sealedBytes -and
        $offset -le [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::MaxLauncherPinOffsetBytes
    )
}

function Assert-BridgeChainPathPositivelyAbsent {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [string] $Message
    )

    try {
        $null = [System.IO.File]::GetAttributes($Path)
    } catch [System.IO.FileNotFoundException] {
        return
    } catch [System.IO.DirectoryNotFoundException] {
        return
    } catch {
        throw $Message
    }
    throw $Message
}

function Assert-BridgeChainPlainDirectory {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [Parameter(Mandatory)] [string] $Message
    )

    $attrs = [System.IO.FileAttributes]0
    try {
        $attrs = [System.IO.File]::GetAttributes($Path)
    } catch {
        throw $Message
    }
    if (
        (($attrs -band [System.IO.FileAttributes]::Directory) -eq 0) -or
        (($attrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
    ) {
        throw $Message
    }
}

function Assert-BridgeNoOrphanChainArtifacts {
    param(
        [Parameter(Mandatory)] [string] $EventsPath,
        [switch] $ForUnsplit
    )

    $full = [System.IO.Path]::GetFullPath($EventsPath)
    $shared = Split-Path -Parent $full
    Assert-BridgeChainPathPositivelyAbsent `
        -Path (Join-Path $shared 'events.seal-intent.json') `
        -Message 'Bridge seal-intent sidecar is present; pending/answered cannot be inferred'
    Assert-BridgeChainPathPositivelyAbsent `
        -Path (Join-Path $shared 'events.chain.json') `
        -Message 'Bridge chain manifest has no matching chain pin; pending/answered cannot be inferred'

    $archiveRoot = Join-Path $shared 'archive'
    $attrs = [System.IO.FileAttributes]0
    $exists = $false
    try {
        $attrs = [System.IO.File]::GetAttributes($archiveRoot)
        $exists = $true
    } catch [System.IO.FileNotFoundException] {
        $exists = $false
    } catch [System.IO.DirectoryNotFoundException] {
        $exists = $false
    }
    if (-not $exists) { return }
    if (
        (($attrs -band [System.IO.FileAttributes]::Directory) -eq 0) -or
        (($attrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
    ) {
        throw 'Bridge history archive directory is invalid or a reparse point; pending/answered cannot be inferred'
    }
    foreach ($entry in [System.IO.Directory]::EnumerateFileSystemEntries($archiveRoot)) {
        $leaf = [System.IO.Path]::GetFileName($entry)
        if ($leaf -imatch '\A[0-9a-f]{64}\.jsonl\.part\z') {
            throw 'Bridge history archive holds an unfinished .part segment; pending/answered cannot be inferred'
        }
        if ($ForUnsplit -and $leaf -imatch '\A[0-9a-f]{64}\.jsonl\z') {
            throw 'Reply history archive has no marker and pin; pending/answered cannot be inferred'
        }
    }
}

function Get-BridgeVerifiedArchiveSegmentListing {
    param(
        [Parameter(Mandatory)] [string] $ArchivePath,
        [Parameter(Mandatory)] [WaggleDance.BridgeVerifiedChainV1.VerifiedChainEntry[]] $Entries
    )

    Assert-BridgeChainPlainDirectory `
        -Path $ArchivePath `
        -Message 'Bridge chain archive directory is missing or a reparse point; pending/answered cannot be inferred'

    $wanted = @{}
    foreach ($entry in $Entries) {
        $wanted[$entry.Sha256] = $entry
    }
    $found = @{}
    foreach ($fsEntry in [System.IO.Directory]::EnumerateFileSystemEntries($ArchivePath)) {
        $leaf = [System.IO.Path]::GetFileName($fsEntry)
        if ($leaf -imatch '\A[0-9a-f]{64}\.jsonl\.part\z') {
            throw 'Bridge chain archive holds unfinished .part file; pending/answered cannot be inferred'
        }
        $segMatch = [regex]::Match($leaf, '\A([0-9a-fA-F]{64})\.jsonl\z')
        if (-not $segMatch.Success) {
            continue
        }
        $lowerSha = $segMatch.Groups[1].Value.ToLowerInvariant()
        if (-not $wanted.ContainsKey($lowerSha)) {
            throw 'Bridge chain archive holds unlisted orphan segment; pending/answered cannot be inferred'
        }
        if ($found.ContainsKey($lowerSha)) {
            throw 'Bridge chain archive holds case-colliding segment file; pending/answered cannot be inferred'
        }
        $itemAttrs = [System.IO.File]::GetAttributes($fsEntry)
        if (
            (($itemAttrs -band [System.IO.FileAttributes]::Directory) -ne 0) -or
            (($itemAttrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
        ) {
            throw 'Bridge chain archive segment is not a plain file; pending/answered cannot be inferred'
        }
        $found[$lowerSha] = [System.IO.Path]::Combine($ArchivePath, $leaf)
    }
    foreach ($sha in $wanted.Keys) {
        if (-not $found.ContainsKey($sha)) {
            throw ('Bridge chain archive is missing listed segment ' + $sha + '.jsonl; pending/answered cannot be inferred')
        }
    }
    return $found
}

function Close-BridgeVerifiedChainSession {
    param([AllowNull()] $Session)

    if ($null -eq $Session) { return }
    if ($null -ne $Session.Segments) {
        foreach ($seg in @($Session.Segments)) {
            if ($null -ne $seg -and $null -ne $seg.Stream) {
                try { $seg.Stream.Dispose() } catch {}
            }
        }
    }
    if ($null -ne $Session.ManifestStream) {
        try { $Session.ManifestStream.Dispose() } catch {}
    }
}

function Open-BridgeVerifiedChainSession {
    param(
        [Parameter(Mandatory)] [string] $EventsPath,
        [Parameter(Mandatory)] [string] $Pin,
        [int64] $RequiredActiveLength = -1L,
        [string] $ExpectedActivePrefixSha256 = ''
    )

    $parsedPin = ConvertFrom-BridgeChainHistoryPin -Pin $Pin
    $fullEvents = [System.IO.Path]::GetFullPath($EventsPath)
    if ((Split-Path -Leaf $fullEvents) -cne 'events.jsonl') {
        throw 'Chain history requires canonical events.jsonl leaf; pending/answered cannot be inferred'
    }
    $shared = Split-Path -Parent $fullEvents
    $archivePath = Join-Path $shared 'archive'
    $manifestPath = Join-Path $shared 'events.chain.json'
    $sealIntentPath = Join-Path $shared 'events.seal-intent.json'
    $generationPath = Join-Path $shared 'events.generation.json'

    Assert-BridgeChainPathPositivelyAbsent `
        -Path $sealIntentPath `
        -Message 'Bridge chain seal-intent is active; pending/answered cannot be inferred'
    Assert-BridgeChainPathPositivelyAbsent `
        -Path $generationPath `
        -Message 'Bridge chain layout forbids legacy events.generation.json; pending/answered cannot be inferred'

    $manifestStream = $null
    $segmentObjects = New-Object 'System.Collections.Generic.List[object]'
    try {
        $manifestAttrs = [System.IO.File]::GetAttributes($manifestPath)
        if (
            (($manifestAttrs -band [System.IO.FileAttributes]::Directory) -ne 0) -or
            (($manifestAttrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
        ) {
            throw 'Bridge chain manifest is not a plain file; pending/answered cannot be inferred'
        }
        # Hold FileShare.Read on events.chain.json so writers cannot replace or mutate it during the session.
        $manifestStream = [System.IO.File]::Open(
            $manifestPath,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::Read
        )
        [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::AssertPlainSingleLinkHandle(
            $manifestStream.SafeFileHandle,
            'events.chain.json'
        )
        $manifestIdentity = Get-BridgeLogFileIdentity -Stream $manifestStream
        [byte[]]$manifestBytes = [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::ReadBoundedStreamExact(
            $manifestStream,
            [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::MaxManifestBytes,
            'events.chain.json'
        )
        $manifest = [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::ParseAndVerifyManifest($manifestBytes)

        # V1 manifests carry no successor active file identity, so rotation requires cold re-bind:
        # require exact head chain digest and exact total sealed byte count from the launch pin.
        if (
            ($manifest.Head -cne $parsedPin.HeadChainDigest) -or
            ($manifest.TotalBytes -ne $parsedPin.SealedBytes)
        ) {
            throw 'Bridge chain manifest differs from launch pin (rotation requires re-bind); pending/answered cannot be inferred'
        }

        $listing = Get-BridgeVerifiedArchiveSegmentListing -ArchivePath $archivePath -Entries $manifest.Entries
        $segStreams = New-Object 'System.IO.FileStream[]' $manifest.Entries.Length

        for ($i = 0; $i -lt $manifest.Entries.Length; $i++) {
            $entry = $manifest.Entries[$i]
            $segPath = [string]$listing[$entry.Sha256]
            $segStream = [System.IO.File]::Open(
                $segPath,
                [System.IO.FileMode]::Open,
                [System.IO.FileAccess]::Read,
                [System.IO.FileShare]::Read
            )
            $segStreams[$i] = $segStream
            [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::AssertPlainSingleLinkHandle(
                $segStream.SafeFileHandle,
                ($entry.Sha256 + '.jsonl')
            )
            $segId = Get-BridgeLogFileIdentity -Stream $segStream
            $segmentObjects.Add([pscustomobject]@{
                Index        = $entry.Index
                Path         = $segPath
                Sha256       = $entry.Sha256
                Chain        = $entry.Chain
                Bytes        = $entry.Bytes
                Rows         = $entry.Rows
                FirstTsUtc   = $entry.FirstTsUtc
                LastTsUtc    = $entry.LastTsUtc
                FileIdentity = $segId
                Entry        = $entry
                Stream       = $segStream
            })
        }

        $activeAttrs = [System.IO.File]::GetAttributes($fullEvents)
        if (
            (($activeAttrs -band [System.IO.FileAttributes]::Directory) -ne 0) -or
            (($activeAttrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
        ) {
            throw 'Active events.jsonl is not a plain file; pending/answered cannot be inferred'
        }

        $activeRangeHash = ''
        $activeObservedLen = 0L
        $activeStream = Open-BridgeLogReadStream -Path $fullEvents
        try {
            $activeId = Get-BridgeLogFileIdentity -Stream $activeStream
            if ($activeId -cne $parsedPin.FileIdentity) {
                throw 'Active events.jsonl file identity differs from launch pin; pending/answered cannot be inferred'
            }
            $scan = [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::VerifySegmentsAndActivePrefix(
                $segStreams,
                $manifest.Entries,
                $activeStream,
                $parsedPin.ActivePrefixLength,
                $parsedPin.PrefixSha256,
                $RequiredActiveLength
            )
            $activeObservedLen = $scan.ActiveObservedLength
            if ($null -ne $scan.ActiveRangeSha256) {
                $activeRangeHash = $scan.ActiveRangeSha256
            }
            if (
                (-not [string]::IsNullOrEmpty($ExpectedActivePrefixSha256)) -and
                ($RequiredActiveLength -lt 0L -or $activeRangeHash -cne $ExpectedActivePrefixSha256.ToLowerInvariant())
            ) {
                throw 'Active events.jsonl prefix hash differs from expected snapshot; pending/answered cannot be inferred'
            }
            $reopened = Open-BridgeLogReadStream -Path $fullEvents
            try {
                if (
                    (Get-BridgeLogFileIdentity -Stream $reopened) -cne $parsedPin.FileIdentity -or
                    $reopened.Length -lt $activeObservedLen
                ) {
                    throw 'Active events.jsonl replaced or truncated during chain verification; pending/answered cannot be inferred'
                }
            } finally {
                $reopened.Dispose()
            }
        } finally {
            $activeStream.Dispose()
        }

        Assert-BridgeChainPathPositivelyAbsent `
            -Path $sealIntentPath `
            -Message 'Bridge chain seal-intent appeared during verification; pending/answered cannot be inferred'
        Assert-BridgeChainPathPositivelyAbsent `
            -Path $generationPath `
            -Message 'Legacy events.generation.json appeared during chain verification; pending/answered cannot be inferred'
        $null = Get-BridgeVerifiedArchiveSegmentListing -ArchivePath $archivePath -Entries $manifest.Entries

        $session = [pscustomobject]@{
            PSTypeName            = 'WaggleDance.BridgeVerifiedChainSession'
            Pin                   = $parsedPin
            EventsPath            = $fullEvents
            SharedPath            = $shared
            ArchivePath           = $archivePath
            ManifestPath          = $manifestPath
            ManifestSha256        = $manifest.ManifestSha256
            ManifestIdentity      = $manifestIdentity
            ManifestBytes         = $manifestBytes
            Manifest              = $manifest
            ManifestStream        = $manifestStream
            Segments              = $segmentObjects.ToArray()
            TotalSealedBytes      = $manifest.TotalBytes
            TotalSealedRows       = $manifest.TotalRows
            ActiveFileIdentity    = $parsedPin.FileIdentity
            ActiveObservedLength  = $activeObservedLen
            ActiveRangeSha256     = $activeRangeHash
        }
        $manifestStream = $null
        $segmentObjects = $null
        return $session
    } catch {
        if ($null -ne $segmentObjects) {
            foreach ($seg in $segmentObjects) {
                if ($null -ne $seg -and $null -ne $seg.Stream) {
                    try { $seg.Stream.Dispose() } catch {}
                }
            }
        }
        if ($null -ne $manifestStream) {
            try { $manifestStream.Dispose() } catch {}
        }
        throw ('Bridge verified chain refused (' + $_.Exception.Message + '); pending/answered cannot be inferred')
    }
}

function Assert-BridgeVerifiedChainSession {
    param(
        [Parameter(Mandatory)] $Session,
        [int64] $RequiredActiveLength = -1L,
        [string] $ExpectedActivePrefixSha256 = ''
    )

    try {
        $sealIntentPath = Join-Path $Session.SharedPath 'events.seal-intent.json'
        $generationPath = Join-Path $Session.SharedPath 'events.generation.json'
        Assert-BridgeChainPathPositivelyAbsent `
            -Path $sealIntentPath `
            -Message 'Bridge chain seal-intent appeared during session'
        Assert-BridgeChainPathPositivelyAbsent `
            -Path $generationPath `
            -Message 'Legacy events.generation.json appeared during chain session'

        [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::AssertPlainSingleLinkHandle(
            $Session.ManifestStream.SafeFileHandle,
            'events.chain.json'
        )
        if ((Get-BridgeLogFileIdentity -Stream $Session.ManifestStream) -cne $Session.ManifestIdentity) {
            throw 'Chain manifest handle identity drifted'
        }
        [byte[]]$currentManifestBytes = [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::ReadBoundedStreamExact(
            $Session.ManifestStream,
            [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::MaxManifestBytes,
            'events.chain.json'
        )
        if (
            ([WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::Sha256HexLower($currentManifestBytes)) -cne
            $Session.ManifestSha256
        ) {
            throw 'Chain manifest bytes changed during session'
        }
        $reopenedManifest = [System.IO.File]::Open(
            $Session.ManifestPath,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::Read
        )
        try {
            if ((Get-BridgeLogFileIdentity -Stream $reopenedManifest) -cne $Session.ManifestIdentity) {
                throw 'Chain manifest path was replaced during session'
            }
        } finally {
            $reopenedManifest.Dispose()
        }

        $listing = Get-BridgeVerifiedArchiveSegmentListing `
            -ArchivePath $Session.ArchivePath `
            -Entries $Session.Manifest.Entries
        $segStreams = New-Object 'System.IO.FileStream[]' $Session.Segments.Length
        for ($i = 0; $i -lt $Session.Segments.Length; $i++) {
            $seg = $Session.Segments[$i]
            $segStreams[$i] = $seg.Stream
            if ((Get-BridgeLogFileIdentity -Stream $seg.Stream) -cne $seg.FileIdentity) {
                throw ('Sealed segment handle identity drifted: ' + $seg.Sha256)
            }
            $reopenedSeg = [System.IO.File]::Open(
                [string]$listing[$seg.Sha256],
                [System.IO.FileMode]::Open,
                [System.IO.FileAccess]::Read,
                [System.IO.FileShare]::Read
            )
            try {
                if ((Get-BridgeLogFileIdentity -Stream $reopenedSeg) -cne $seg.FileIdentity) {
                    throw ('Sealed segment path replaced during session: ' + $seg.Sha256)
                }
            } finally {
                $reopenedSeg.Dispose()
            }
        }

        $activeAttrs = [System.IO.File]::GetAttributes($Session.EventsPath)
        if (
            (($activeAttrs -band [System.IO.FileAttributes]::Directory) -ne 0) -or
            (($activeAttrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
        ) {
            throw 'Active events.jsonl became non-plain during chain session'
        }

        $scan = $null
        $activeStream = Open-BridgeLogReadStream -Path $Session.EventsPath
        try {
            if ((Get-BridgeLogFileIdentity -Stream $activeStream) -cne $Session.Pin.FileIdentity) {
                throw 'Active events.jsonl identity changed during chain session'
            }
            $scan = [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::VerifySegmentsAndActivePrefix(
                $segStreams,
                $Session.Manifest.Entries,
                $activeStream,
                $Session.Pin.ActivePrefixLength,
                $Session.Pin.PrefixSha256,
                $RequiredActiveLength
            )
            if (
                (-not [string]::IsNullOrEmpty($ExpectedActivePrefixSha256)) -and
                ($RequiredActiveLength -lt 0L -or $scan.ActiveRangeSha256 -cne $ExpectedActivePrefixSha256.ToLowerInvariant())
            ) {
                throw 'Active events.jsonl prefix bytes changed during chain session'
            }
            $reopenedActive = Open-BridgeLogReadStream -Path $Session.EventsPath
            try {
                if (
                    (Get-BridgeLogFileIdentity -Stream $reopenedActive) -cne $Session.Pin.FileIdentity -or
                    $reopenedActive.Length -lt $scan.ActiveObservedLength
                ) {
                    throw 'Active events.jsonl replaced or truncated during chain recheck'
                }
            } finally {
                $reopenedActive.Dispose()
            }
        } finally {
            $activeStream.Dispose()
        }

        Assert-BridgeChainPathPositivelyAbsent `
            -Path $sealIntentPath `
            -Message 'Bridge chain seal-intent appeared after recheck'
        Assert-BridgeChainPathPositivelyAbsent `
            -Path $generationPath `
            -Message 'Legacy events.generation.json appeared after chain recheck'

        return [pscustomobject]@{
            CombinedPrefixSha256 = $scan.CombinedPrefixSha256
            ActiveRangeSha256    = $scan.ActiveRangeSha256
            ActiveObservedLength = $scan.ActiveObservedLength
        }
    } catch {
        throw ('Bridge verified chain recheck refused (' + $_.Exception.Message + '); pending/answered cannot be inferred')
    }
}

function Read-BridgeVerifiedChainSegmentBytes {
    param(
        [Parameter(Mandatory)] $Session,
        [Parameter(Mandatory)] [int] $Index
    )

    if ($Index -lt 0 -or $Index -ge $Session.Segments.Length) {
        throw 'Bridge chain segment index out of range; pending/answered cannot be inferred'
    }
    $seg = $Session.Segments[$Index]
    try {
        [byte[]]$bytes = [WaggleDance.BridgeVerifiedChainV1.ChainVerifier]::ReadVerifiedSegmentBytes(
            $seg.Stream,
            $seg.Entry
        )
        return ,$bytes
    } catch {
        throw ('Bridge verified chain segment read refused (' + $_.Exception.Message + '); pending/answered cannot be inferred')
    }
}
