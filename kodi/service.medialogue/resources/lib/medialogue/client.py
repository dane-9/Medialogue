"""Talking to Medialogue."""

import gzip
import json
import socket
import urllib.error
import urllib.request


class MedialogueError(Exception):
    """Something to show the person: what went wrong, in words."""


class NotConnected(MedialogueError):
    """Medialogue no longer knows this Kodi."""


def clean_url(text):
    """What someone typed with a remote, as an address."""
    text = text.strip().rstrip('/')
    if not text:
        return ''
    return text if '://' in text else 'http://' + text


class Client:
    def __init__(self, url, token=None):
        self.url = clean_url(url)
        self.token = token

    def _request(self, method, path, body=None, headers=None, timeout=60):
        headers = dict({'Accept': 'application/json', 'Accept-Encoding': 'gzip'}, **(headers or {}))
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        try:
            request = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                if response.headers.get('Content-Encoding') == 'gzip':
                    raw = gzip.decompress(raw)
                return (json.loads(raw.decode('utf-8')) if raw else None), response.headers
        except urllib.error.HTTPError as error:
            if error.code == 304:
                return None, error.headers
            if error.code == 401:
                raise NotConnected('Medialogue no longer knows this Kodi. Set it up again.')
            raise MedialogueError(self._message(error))
        except (urllib.error.URLError, socket.timeout, OSError) as error:
            raise MedialogueError('Medialogue did not answer at {} ({}).'.format(self.url, getattr(error, 'reason', error)))
        except ValueError:
            raise MedialogueError('{} answered, but it is not Medialogue.'.format(self.url))

    @staticmethod
    def _message(error):
        try:
            raw = error.read()
            if error.headers.get('Content-Encoding') == 'gzip':
                raw = gzip.decompress(raw)
            return json.loads(raw.decode('utf-8'))['error']['message']
        except Exception:  # whatever came back, it is not one of Medialogue's errors
            return 'Medialogue answered with error {}.'.format(error.code)

    def check(self):
        answer, _ = self._request('GET', '/readyz', timeout=10)
        if not isinstance(answer, dict) or 'status' not in answer:
            raise MedialogueError('{} answered, but it is not Medialogue.'.format(self.url))

    def pair(self, code, name):
        answer, _ = self._request('POST', '/api/v1/kodi/pair', {'code': code, 'name': name}, timeout=20)
        self.token = answer['token']
        return self.token

    def library(self, revision=None):
        """The library, or None if it is still ``revision``."""
        headers = {'If-None-Match': '"{}"'.format(revision)} if revision else None
        answer, _ = self._request('GET', '/api/v1/kodi/library', headers=headers, timeout=180)
        return answer

    def report(self, status):
        self._request('PUT', '/api/v1/kodi/status', status, timeout=20)
