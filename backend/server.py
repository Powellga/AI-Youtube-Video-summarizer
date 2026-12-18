"""
YouTube Summary Service - Flask Backend
Uses yt-dlp for reliable transcript fetching
With crash resilience and auto-recovery
"""

from flask import Flask, jsonify, request
from flask_cors import CORS
import anthropic
import os
import json
import logging
import subprocess
import sys
import time
from datetime import datetime

# Setup logging - also log to file for debugging crashes
LOG_FILE = os.path.join(os.path.expanduser('~'), 'YouTubeSummarizer_server.log')
from logging.handlers import RotatingFileHandler

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(LOG_FILE, maxBytes=5*1024*1024, backupCount=3)
    ]
)

app = Flask(__name__)
CORS(app)

# Configuration file path
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')

# Reusable Anthropic client (created once, reused)
_anthropic_client = None
_anthropic_api_key = None

# In-flight request deduplication: video_id -> {result, event}
_inflight = {}
_inflight_lock = __import__('threading').Lock()

# Transcript cache: video_id -> transcript (successful fetches only)
# Bounded to avoid memory bloat; validation re-uses summary's transcript.
_transcript_cache = {}
_transcript_cache_order = []
_transcript_cache_lock = __import__('threading').Lock()
_TRANSCRIPT_CACHE_MAX = 200

def _cache_get(video_id):
    with _transcript_cache_lock:
        return _transcript_cache.get(video_id)

def _cache_put(video_id, transcript):
    with _transcript_cache_lock:
        if video_id in _transcript_cache:
            return
        _transcript_cache[video_id] = transcript
        _transcript_cache_order.append(video_id)
        while len(_transcript_cache_order) > _TRANSCRIPT_CACHE_MAX:
            evict = _transcript_cache_order.pop(0)
            _transcript_cache.pop(evict, None)

def load_config():
    """Load configuration from file"""
    try:
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, 'r') as f:
                return json.load(f)
    except (json.JSONDecodeError, IOError) as e:
        logging.error(f'Error loading config: {e}')
    return {'anthropic_api_key': '', 'model': 'claude-haiku-4-5-20241022'}

def save_config(config):
    """Save configuration to file"""
    try:
        with open(CONFIG_FILE, 'w') as f:
            json.dump(config, f, indent=2)
    except IOError as e:
        logging.error(f'Error saving config: {e}')

def get_anthropic_client():
    """Get or create reusable Anthropic client"""
    global _anthropic_client, _anthropic_api_key
    config = load_config()
    api_key = config.get('anthropic_api_key')

    if not api_key:
        return None

    # Recreate client only if API key changed
    if _anthropic_client is None or _anthropic_api_key != api_key:
        _anthropic_client = anthropic.Anthropic(
            api_key=api_key,
            timeout=60.0  # 60s hard timeout - prevents server from hanging forever
        )
        _anthropic_api_key = api_key
        logging.info('Created new Anthropic client')

    return _anthropic_client

def _run_transcript_subprocess(video_id):
    """Run yt-dlp in a separate process, kill it hard on timeout."""
    cookies_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cookies.txt')
    # yt-dlp rejects cookie files without the Netscape header, so skip empty/invalid ones
    cookies_valid = False
    try:
        with open(cookies_path, 'r', encoding='utf-8', errors='ignore') as f:
            first_line = f.readline()
        cookies_valid = first_line.startswith('# Netscape HTTP Cookie File') or first_line.startswith('# HTTP Cookie File')
    except OSError:
        pass
    cookies_line = f"'cookiefile': r'{cookies_path}'," if cookies_valid else ''
    script = f'''
import yt_dlp, requests, json, sys, re, html, os, time
DEADLINE = time.time() + 38  # stay under the parent's 45s hard kill
try:
    from curl_cffi import requests as curlreq
except Exception:
    curlreq = None
from http.cookiejar import MozillaCookieJar
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
HEADERS = {{
    'User-Agent': UA,
    'Accept': '*/*',
    'Accept-Language': 'en-US,en;q=0.9',
    'Referer': 'https://www.youtube.com/',
    'Origin': 'https://www.youtube.com',
}}
COOKIES = None
COOKIES_PATH = r'{cookies_path}'
if os.path.exists(COOKIES_PATH):
    try:
        jar = MozillaCookieJar(COOKIES_PATH)
        jar.load(ignore_discard=True, ignore_expires=True)
        COOKIES = jar
    except Exception:
        pass
ydl_opts = {{
    'writesubtitles': True,
    'writeautomaticsub': True,
    'subtitleslangs': ['en'],
    'skip_download': True,
    'quiet': True,
    'no_warnings': True,
    'socket_timeout': 10,
    'retries': 1,
    'extractor_retries': 0,
    'http_headers': {{'User-Agent': UA}},
    {cookies_line}
}}

def parse_json3(text):
    data = json.loads(text)
    parts = []
    for event in data.get('events', []):
        for seg in event.get('segs', []) or []:
            if 'utf8' in seg:
                parts.append(seg['utf8'])
    return ' '.join(parts).replace('\\n', ' ').strip()

def parse_vtt_or_srv(text):
    # Strip XML/HTML tags and timing lines; works for srv1/srv2/srv3/vtt/ttml.
    text = re.sub(r'<[^>]+>', ' ', text)
    text = html.unescape(text)
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('WEBVTT') or '-->' in line:
            continue
        if re.match(r'^\\d+$', line):
            continue
        lines.append(line)
    return ' '.join(lines).strip()

COOKIE_DICT = {{c.name: c.value for c in COOKIES}} if COOKIES else None

def http_get(url):
    # YouTube throttles caption downloads from plain-requests TLS fingerprints,
    # often stalling them at ~0 bytes/sec, so prefer curl_cffi with Chrome
    # impersonation and a hard per-attempt time cap.
    if curlreq is not None:
        return curlreq.get(url, headers=HEADERS, cookies=COOKIE_DICT,
                           timeout=6, impersonate='chrome')
    return requests.get(url, headers=dict(HEADERS, Connection='close'),
                        cookies=COOKIE_DICT, timeout=(5, 7))

def fetch_caption(url, ext):
    last_exc = None
    for attempt in range(3):
        if time.time() >= DEADLINE:
            break
        try:
            resp = http_get(url)
            if resp.status_code != 200 or not resp.content:
                raise RuntimeError(f"YouTube returned HTTP {{resp.status_code}} ({{len(resp.content)}} bytes) for {{ext}}")
            body = resp.text
            if body.lstrip().startswith('#EXTM3U'):
                # HLS subtitle manifest: the real caption files are the URLs inside
                seg_urls = [ln.strip() for ln in body.splitlines() if ln.strip().startswith('http')]
                if not seg_urls:
                    raise RuntimeError(f"empty HLS manifest for {{ext}}")
                parts = []
                for seg_url in seg_urls[:20]:
                    if time.time() >= DEADLINE:
                        raise RuntimeError('caption fetch deadline exceeded')
                    seg = http_get(seg_url)
                    if seg.status_code != 200:
                        raise RuntimeError(f"HTTP {{seg.status_code}} for HLS segment ({{ext}})")
                    parts.append(seg.text)
                body = '\\n'.join(parts)
            if ext == 'json3':
                return parse_json3(body)
            return parse_vtt_or_srv(body)
        except RuntimeError:
            raise
        except Exception as e:
            last_exc = e
    raise last_exc if last_exc else RuntimeError('caption fetch deadline exceeded')

try:
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info("https://www.youtube.com/watch?v={video_id}", download=False)
        captions = info.get('subtitles', {{}}).get('en', []) or info.get('automatic_captions', {{}}).get('en', [])
        if not captions:
            print(json.dumps({{"error": "No English captions available"}}))
            sys.exit(0)
        # vtt/srt first: YouTube stalls json3/srv* downloads (unauthenticated)
        # since 2026-08-31, while vtt/srt/ttml still download normally.
        preferred = ['vtt', 'srt', 'ttml', 'json3', 'srv3', 'srv2', 'srv1']
        captions.sort(key=lambda c: preferred.index(c.get('ext')) if c.get('ext') in preferred else 99)
        last_err = None
        for cap in captions:
            ext = cap.get('ext')
            if ext not in preferred:
                continue
            try:
                transcript = fetch_caption(cap['url'], ext)
                if transcript:
                    print(json.dumps({{"transcript": transcript}}))
                    sys.exit(0)
                last_err = f"empty transcript from {{ext}}"
            except Exception as e:
                last_err = f"{{ext}}: {{e}}"
        print(json.dumps({{"error": last_err or "Could not parse captions"}}))
except Exception as e:
    print(json.dumps({{"error": str(e)}}))
'''
    try:
        proc = subprocess.Popen(
            [sys.executable, '-c', script],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        )
        try:
            stdout, stderr = proc.communicate(timeout=45)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            logging.error(f'yt-dlp subprocess killed after 45s for {video_id}')
            return None, "Transcript fetch timed out. Please try again."

        if proc.returncode != 0:
            logging.error(f'yt-dlp subprocess failed for {video_id}: {(stderr or "")[-200:]}')
            return None, "Transcript fetch failed"

        output = stdout.strip()
        if not output:
            logging.error(f'yt-dlp subprocess returned empty output for {video_id}')
            return None, "No transcript data returned"

        # yt-dlp may print warnings to stdout despite quiet=True; the wrapper
        # script's JSON result is always the last line.
        result = None
        for line in reversed(output.splitlines()):
            line = line.strip()
            if line.startswith('{') and line.endswith('}'):
                try:
                    result = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
        if result is None:
            logging.error(f'No JSON line in yt-dlp output for {video_id}: {output[-300:]}')
            return None, "YouTube response could not be parsed (try updating yt-dlp)"

        if 'error' in result:
            err = result['error']
            if 'not a bot' in err or 'Sign in to confirm' in err:
                logging.error(f'YouTube bot check for {video_id}: {err[:150]}')
                return None, ("YouTube is blocking transcript requests from this "
                              "network (bot check). This happens when traffic goes "
                              "through a VPN or datacenter address. Disconnect the "
                              "VPN, or add YouTube cookies to backend\\cookies.txt.")
            return None, err
        return result['transcript'], None

    except json.JSONDecodeError as e:
        logging.error(f'Bad JSON from yt-dlp subprocess for {video_id}: {e}')
        return None, "Transcript fetch failed"
    except Exception as e:
        logging.error(f'Transcript fetch error for {video_id}: {e}')
        return None, str(e)


def get_transcript(video_id):
    """Fetch transcript with caching + deduplication. Cached transcripts skip yt-dlp
    entirely. Otherwise: if another request for the same video is already in flight,
    wait for that result instead of spawning a second subprocess."""
    import threading

    cached = _cache_get(video_id)
    if cached is not None:
        logging.info(f'Cache hit for {video_id} ({len(cached)} chars)')
        return cached, None

    with _inflight_lock:
        if video_id in _inflight:
            logging.info(f'Dedup: waiting on existing request for {video_id}')
            entry = _inflight[video_id]
        else:
            entry = {'event': threading.Event(), 'result': None}
            _inflight[video_id] = entry
            entry['_owner'] = True

    if not entry.get('_owner'):
        # Wait for the other thread's result (up to 25s)
        entry['event'].wait(timeout=25)
        if entry['result'] is not None:
            return entry['result']
        return None, "Transcript fetch timed out. Please try again."

    try:
        result = _run_transcript_subprocess(video_id)
        entry['result'] = result
        transcript, error = result
        if transcript and not error:
            _cache_put(video_id, transcript)
        return result
    finally:
        entry['event'].set()
        with _inflight_lock:
            _inflight.pop(video_id, None)

@app.route('/health', methods=['GET'])
def health():
    """Health check endpoint"""
    return jsonify({
        'status': 'running',
        'timestamp': datetime.now().isoformat(),
        'version': '2.7.2'
    })

@app.route('/config', methods=['GET', 'POST'])
def config_endpoint():
    """Get or update configuration"""
    if request.method == 'GET':
        config = load_config()
        return jsonify({
            'api_key_set': bool(config.get('anthropic_api_key')),
            'model': config.get('model', 'claude-haiku-4-5-20241022')
        })
    
    elif request.method == 'POST':
        data = request.json
        config = load_config()
        
        if 'anthropic_api_key' in data:
            config['anthropic_api_key'] = data['anthropic_api_key']
            global _anthropic_client
            _anthropic_client = None
        if 'model' in data:
            config['model'] = data['model']
        
        save_config(config)
        return jsonify({'success': True})

@app.route('/transcript/<video_id>', methods=['GET'])
def transcript_endpoint(video_id):
    """Fetch transcript for a YouTube video"""
    try:
        logging.info(f'Fetching transcript for: {video_id}')
        transcript, error = get_transcript(video_id)
        
        if error:
            return jsonify({'success': False, 'error': error}), 400
        
        logging.info(f'Got transcript: {len(transcript)} chars')
        return jsonify({
            'success': True,
            'transcript': transcript,
            'length': len(transcript)
        })
        
    except Exception as e:
        logging.error(f'Error: {str(e)}')
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/summarize', methods=['POST'])
def summarize():
    """Summarize a YouTube video"""
    try:
        data = request.json
        video_id = data.get('video_id')
        
        if not video_id:
            return jsonify({'success': False, 'error': 'video_id required'}), 400
        
        logging.info(f'Summarizing: {video_id}')
        
        transcript, error = get_transcript(video_id)
        if error:
            return jsonify({'success': False, 'error': error}), 400
        
        logging.info(f'Transcript: {len(transcript)} chars')
        
        max_chars = 50000
        if len(transcript) > max_chars:
            half = max_chars // 2
            transcript = transcript[:half] + '\n\n[...truncated...]\n\n' + transcript[-half:]
        
        client = get_anthropic_client()
        if not client:
            return jsonify({'success': False, 'error': 'API key not configured'}), 400
        
        config = load_config()
        logging.info('Calling Claude API...')

        try:
            message = client.messages.create(
                model=config.get('model', 'claude-haiku-4-5-20241022'),
                max_tokens=200,
                messages=[{
                    'role': 'user',
                    'content': f'Summarize this YouTube transcript in 2-3 sentences:\n\n{transcript}'
                }]
            )
        except Exception as api_err:
            logging.error(f'Claude API call failed: {api_err}')
            return jsonify({'success': False, 'error': f'AI service error: {api_err}'}), 502

        summary = message.content[0].text
        logging.info(f'Summary: {summary[:100]}...')
        
        return jsonify({
            'success': True,
            'summary': summary
        })
        
    except Exception as e:
        logging.error(f'Summarize error: {str(e)}')
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/validate', methods=['POST'])
def validate():
    """Validate a summary two ways with Claude Opus 5 + web search:
    fidelity (does it represent the transcript) and truth (are the claims
    actually true in reality)."""
    try:
        data = request.json
        summary = data.get('summary')
        video_id = data.get('video_id')
        
        if not summary:
            return jsonify({'success': False, 'error': 'summary required'}), 400
        
        logging.info(f'Validating summary for video: {video_id}')
        
        client = get_anthropic_client()
        if not client:
            return jsonify({'success': False, 'error': 'API key not configured'}), 400
        
        # Fetch the transcript again for Opus to cross-reference
        transcript = None
        if video_id:
            transcript, error = get_transcript(video_id)
            if error:
                logging.warning(f'Could not fetch transcript for validation: {error}')
        
        # Build the validation prompt
        if transcript:
            max_chars = 50000
            if len(transcript) > max_chars:
                half = max_chars // 2
                transcript = transcript[:half] + '\n\n[...truncated...]\n\n' + transcript[-half:]
            
            validation_prompt = f"""You are a fact-checker. A summary was generated from a YouTube video transcript. Evaluate it on two SEPARATE axes and never conflate them:

1. FIDELITY: Does the summary faithfully represent what the transcript says? Note misrepresentations, distortions, or omissions that flatter the video's narrative. Fidelity is NOT truth: a faithful summary of a false video still scores high on fidelity.

2. TRUTH: Are the factual claims actually true in the real world? Check the key claims independently against your own knowledge, using web search when a claim is recent, obscure, or you are unsure. Pay special attention to proper nouns: names, court case captions, citations, dates, and numbers are often garbled in auto-transcripts - verify them rather than assuming the transcript's version is right. A claim can match the transcript and still be false; say so explicitly.

SUMMARY TO VALIDATE:
{summary}

ORIGINAL TRANSCRIPT:
{transcript}

Respond in exactly this format, total under 130 words:
VERDICT: one of ACCURATE, MOSTLY ACCURATE, PARTIALLY ACCURATE, MISLEADING, INACCURATE - the overall rating, which must reflect the WORSE of the two axes (untrue claims cap the verdict no matter how faithful the summary is).
FIDELITY: 1-2 sentences on how faithfully the summary represents the transcript.
TRUTH: 2-4 sentences naming the key claims you checked and whether each is true, false, or unverifiable; call out garbled names or citations and framing bias or flattering omissions."""
        else:
            validation_prompt = f"""You are a fact-checker. Evaluate the following summary generated from a YouTube video. The transcript is unavailable, so assess the truthfulness of the claims themselves: check the key claims against your own knowledge, using web search when a claim is recent, obscure, or you are unsure. Verify proper nouns (names, case citations, dates, numbers) rather than assuming they are right.

SUMMARY TO VALIDATE:
{summary}

Respond in exactly this format, total under 130 words:
VERDICT: one of ACCURATE, MOSTLY ACCURATE, PARTIALLY ACCURATE, MISLEADING, INACCURATE.
TRUTH: 2-4 sentences naming the key claims you checked and whether each is true, false, or unverifiable; note any framing bias."""
        
        logging.info('Calling Claude Opus for validation...')

        try:
            convo = [{'role': 'user', 'content': validation_prompt}]
            for _ in range(3):
                message = client.with_options(timeout=75.0).messages.create(
                    model='claude-opus-5',
                    max_tokens=4000,
                    tools=[{
                        'type': 'web_search_20260209',
                        'name': 'web_search',
                        'max_uses': 3
                    }],
                    messages=convo
                )
                # Server-side web search can pause the turn; continue until done
                if message.stop_reason != 'pause_turn':
                    break
                convo.append({'role': 'assistant', 'content': message.content})
        except Exception as api_err:
            logging.error(f'Claude Opus API call failed: {api_err}')
            return jsonify({'success': False, 'error': f'Validation service error: {api_err}'}), 502

        # Web-search citations split the answer into multiple contiguous text
        # blocks; join with no separator to avoid mid-sentence breaks.
        validation = ''.join(b.text for b in message.content if b.type == 'text').strip()
        logging.info(f'Validation result: {validation[:100]}...')
        
        return jsonify({
            'success': True,
            'validation': validation
        })
        
    except Exception as e:
        logging.error(f'Validation error: {str(e)}')
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/test-api-key', methods=['POST'])
def test_api_key():
    """Test if API key works"""
    try:
        data = request.json
        api_key = data.get('api_key')
        
        if not api_key:
            return jsonify({'success': False, 'error': 'API key required'}), 400
        
        client = anthropic.Anthropic(api_key=api_key)
        client.messages.create(
            model='claude-haiku-4-5-20241022',
            max_tokens=10,
            messages=[{'role': 'user', 'content': 'Hi'}]
        )
        
        return jsonify({'success': True, 'message': 'API key is valid!'})
        
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

if __name__ == '__main__':
    logging.info('='*50)
    logging.info('Starting YouTube Summary Service v2.7.2')
    logging.info(f'Log file: {LOG_FILE}')
    logging.info('='*50)

    from waitress import serve
    logging.info('Starting Waitress server on http://127.0.0.1:5000')
    serve(app, host='127.0.0.1', port=5000, threads=16)
