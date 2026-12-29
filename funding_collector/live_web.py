"""Loopback-only single-owner live UI. Separate from the legacy paper HTTP app.

make_server(root, *, host='127.0.0.1', port=8765, origin=None,
            service_factory=None, session_ttl=3600) -> HTTPServer
The factory seam supplies a service only, never bypasses owner authentication.
"""
import argparse
import getpass
import hmac
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import resource
import threading
from urllib.parse import urlsplit
import warnings
from .domain import Reject
from .web_auth import OwnerAuth, Sessions, RateLimit, initialize_owner

ASSETS=Path(__file__).with_name('live_ui')
CONNECTION_ERRORS={'lighter_account_index_invalid','lighter_api_key_index_invalid',
                   'lighter_private_key_invalid','connection_exists','connection_password_invalid'}


def unique(pairs):
    out={}
    for k,v in pairs:
        if k in out:raise ValueError('duplicate')
        out[k]=v
    return out


class Server(ThreadingHTTPServer):
    daemon_threads=True
    block_on_close=False
    def handle_error(self,request,address):pass
    def server_close(self):
        if hasattr(self, 'portfolio'):
            self.portfolio.stop.set()
            self.portfolio.worker.join()
        if hasattr(self,'sessions'):self.sessions.close()
        if hasattr(self,'service'):self.service.close()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server_version='Live'
    sys_version=''
    protocol_version='HTTP/1.0'
    def setup(self):
        super().setup();self.connection.settimeout(5)
    def log_message(self,*args):pass
    def log_error(self,*args):pass
    def send_error(self,code,message=None,explain=None):
        self.reply(code,{'error':'invalid_request'})
    def reply(self,code,data,*,cookie=None,content_type='application/json'):
        raw=json.dumps(data,separators=(',',':'),allow_nan=False).encode() if content_type=='application/json' else data
        self.send_response(code)
        for k,v in {'Content-Type':content_type,'Content-Length':str(len(raw)),'Cache-Control':'no-store',
                    'X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer',
                    'X-Frame-Options':'DENY','Content-Security-Policy':"default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self' wss://api.hyperliquid.xyz wss://mainnet.zklighter.elliot.ai wss://api.rh.lighter.xyz wss://fstream.asterdex.com wss://api.starknet.extended.exchange; img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"}.items():self.send_header(k,v)
        if cookie:self.send_header('Set-Cookie',cookie)
        self.end_headers();self.wfile.write(raw);self.close_connection=True
    def cookie(self,name,value,*,clear=False):
        return f'{name}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={0 if clear else self.server.sessions.ttl}'+('; Secure' if self.server.secure else '')
    def cookies(self):
        values=self.headers.get_all('Cookie',[])
        if len(values)>1:raise ValueError()
        c=SimpleCookie();c.load(values[0] if values else '')
        return c
    def token(self,name):
        c=self.cookies();return c[name].value if name in c else ''
    def boundary(self):
        s=self.server
        if self.headers.get_all('Host',[])!=[s.public_host]:return 403
        origin=self.headers.get_all('Origin',[])
        if (self.command=='POST' and origin!=[s.origin]) or (origin and origin!=[s.origin]):return 403
        if self.headers.get_all('Transfer-Encoding',[]):return 400
        lengths=self.headers.get_all('Content-Length',[])
        if len(lengths)>1:return 400
        if lengths:
            if not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0])>8:return 400
            if int(lengths[0])>16384:return 413
        if self.command=='POST' and not lengths:return 400
        if len(self.headers.get_all('X-CSRF-Token',[]))>1:return 403
        return None
    def body(self,fields,optional=()):
        if self.headers.get_all('Content-Type',[])!=['application/json']:raise ValueError()
        n=int(self.headers['Content-Length']);raw=self.rfile.read(n)
        if len(raw)!=n:raise ValueError()
        data=json.loads(raw,object_pairs_hook=unique,parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))
        if not isinstance(data,dict) or not fields<=set(data)<=fields.union(optional):raise ValueError()
        return data
    def runtime_operation(self, name, fields, token, csrf):
        """Original request authority fences parsing, custody commits and every reply."""
        import hashlib
        s=self.server
        authority_id=hashlib.sha256(token.encode()).hexdigest()
        with s.sessions.lock:
            if s.sessions.validate(token)!=csrf:return self.reply(401,{'error':'authentication_required'})
            with s.service._meta:epoch=s.service._epoch
        acquired=False
        try:
            if not s.mutation_limit.allow() or not s.kdf.acquire(blocking=False):
                status,result=429,{'error':'rate_limited'}
            else:
                acquired=True
                if name == 'launch_exit':
                    data = self.body(fields, ('exit_mode', 'target_spread_bps', 'min_spread_bps', 'round_trip', 'staged_exit'))
                    if 'exit_mode' in data:
                        if set(data) != fields | {'exit_mode'} or data['exit_mode'] not in ('points', 'evedex_market'):
                            raise ValueError('invalid exit mode')
                    elif 'target_spread_bps' in data:
                        if set(data) != fields | {'target_spread_bps'} or not isinstance(data['target_spread_bps'], str):
                            raise ValueError('invalid target exit')
                    elif 'min_spread_bps' not in data:
                        raise ValueError('missing exit threshold')
                elif name == 'launch_points':
                    data = self.body(fields, ('restart_of',))
                else:
                    data = self.body(fields)
                s.service._authorization_lock=s.sessions.lock
                s.service._authorization=lambda:s.sessions.validate(token)==csrf
                result=getattr(s.service,name)(**data,authority_id=authority_id,epoch=epoch)
                status=200
        except Reject as error:
            safe={'runtime_locked','positions_not_flat','open_orders_present','strategy_mismatch',
                    'strategy_running','archive_reconciliation_required','entropy_agent_name_mismatch','leverage_limit','leverage_unavailable','lighter_nonce_conflict',
                     'connection_in_use','connection_not_found','connection_exists','strategy_market_in_use',
                       'strategy_account_in_use','entry_decision_stale','exit_adapter_unsupported','invalid_points_schedule'}
            code=str(error)
            status,result=409,{'error':code if code in safe or name=='update_connection' and code in CONNECTION_ERRORS else 'operation_refused'}
        except (ValueError,TypeError,KeyError,UnicodeError):status,result=400,{'error':'invalid_request'}
        except Exception:status,result=500,{'error':'operation_failed'}
        finally:
            if acquired:s.kdf.release()
        with s.sessions.lock:
            if s.sessions.validate(token)!=csrf:return self.reply(401,{'error':'authentication_required'})
            with s.service._meta:
                if epoch!=s.service._epoch:return self.reply(409,{'error':'operation_refused'})
            return self.reply(status,result)

    def do_GET(self):self.dispatch()
    def do_POST(self):self.dispatch()
    def dispatch(self):
        try:self.route()
        except (BrokenPipeError,ConnectionResetError,TimeoutError):pass
        except (ValueError,TypeError,KeyError,UnicodeError):self.reply(400,{'error':'invalid_request'})
        except Reject:self.reply(409,{'error':'operation_refused'})
        except Exception:self.reply(500,{'error':'operation_failed'})
    def route(self):
        s=self.server
        code=self.boundary()
        if code:return self.reply(code,{'error':'request_rejected'})
        path=self.path
        if self.command=='GET' and path in ('/','/app.js','/ws-prices.js','/style.css','/caret.svg'):
            name={'/':'index.html','/app.js':'app.js','/ws-prices.js':'ws-prices.js','/style.css':'style.css','/caret.svg':'caret.svg'}[path]
            return self.reply(200,(ASSETS/name).read_bytes(),content_type={'/':'text/html; charset=utf-8','/app.js':'text/javascript; charset=utf-8','/ws-prices.js':'text/javascript; charset=utf-8','/style.css':'text/css; charset=utf-8','/caret.svg':'image/svg+xml'}[path])
        if self.command=='GET' and path=='/api/health':return self.reply(200,{'ok':True})
        csrf=s.sessions.validate(self.token('fc_session'))
        if self.command=='GET' and path=='/api/auth/status':
            if csrf:return self.reply(200,dict(authenticated=True,csrf_token=csrf,configured=True))
            challenge=s.sessions.challenge(self.token('fc_challenge'))
            return self.reply(200,dict(authenticated=False,csrf_token=challenge,configured=True),cookie=self.cookie('fc_challenge',challenge))
        header=self.headers.get('X-CSRF-Token','')
        if self.command=='POST' and path=='/api/auth/login':
            challenge=self.token('fc_challenge')
            if not s.sessions.challenge_valid(challenge) or not hmac.compare_digest(challenge,header):return self.reply(403,{'error':'request_rejected'})
            if not s.login_limit.allow() or not s.kdf.acquire(blocking=False):return self.reply(429,{'error':'rate_limited'})
            try:
                data=self.body({'password'})
                if not s.owner.verify(data['password']):
                    result=(401,{'error':'login_failed'},None)
                else:
                    token,csrf=s.sessions.issue()
                    result=(200,dict(authenticated=True,csrf_token=csrf,configured=True),self.cookie('fc_session',token))
            finally:s.kdf.release()
            return self.reply(result[0],result[1],cookie=result[2])
        # Authenticate before parsing a private body, including unknown routes.
        if not csrf:return self.reply(401,{'error':'authentication_required'})
        if self.command=='POST' and not hmac.compare_digest(csrf,header):return self.reply(403,{'error':'request_rejected'})
        if self.command=='POST' and path=='/api/auth/logout':
            self.body(set())
            if not s.sessions.revoke_if(self.token('fc_session')):return self.reply(401,{'error':'authentication_required'})
            # Revoked tokens are unusable. Do not emit a delayed cookie deletion
            # that could overwrite a newer login's HttpOnly session cookie.
            return self.reply(200,dict(authenticated=False,csrf_token='',configured=True))
        if self.command=='GET' and path.split('?',1)[0]=='/api/live/price':
            from urllib.parse import parse_qsl
            token=self.token('fc_session')
            status,result=200,None
            try:
                if len(path)>512:raise ValueError()
                fields=unique(parse_qsl(urlsplit(path).query,keep_blank_values=True,strict_parsing=True,max_num_fields=2))
                if set(fields)!={'deployment','symbol'}:raise ValueError()
                if not s.public_read_limit.allow():
                    status,result=429,{'error':'rate_limited'}
                else:result=s.service.price(**fields)
            except Reject:status,result=409,{'error':'operation_refused'}
            except (ValueError,TypeError,KeyError,UnicodeError):status,result=400,{'error':'invalid_request'}
            except Exception:status,result=500,{'error':'operation_failed'}
            # Revalidate on all outcomes, including parser/provider errors.
            with s.sessions.lock:
                if s.sessions.validate(token)!=csrf:
                    return self.reply(401,{'error':'authentication_required'})
                return self.reply(status,result)
        if self.command=='GET' and path.startswith('/api/live/markets/'):
            deployment=path.removeprefix('/api/live/markets/')
            if not deployment or '/' in deployment or '?' in deployment:
                return self.reply(404,{'error':'not_found'})
            token=self.token('fc_session')
            refused=False;result=None
            try:result=s.service.venue_markets(deployment)
            except Reject:refused=True
            # Fence failures too: expiry/logout takes precedence over read errors.
            if s.sessions.validate(token)!=csrf:
                return self.reply(401,{'error':'authentication_required'})
            if refused:return self.reply(409,{'error':'operation_refused'})
            return self.reply(200,result)
        history=path.split('?',1)[0]
        if self.command=='POST' and path=='/api/live/history/delete':
            fields=self.body({'strategy_id','confirmed'})
            with s.sessions.lock:
                if s.sessions.validate(self.token('fc_session'))!=csrf:
                    return self.reply(401,{'error':'authentication_required'})
                return self.reply(200,s.service.delete_trade_history(**fields))
        history_stats=self.command=='GET' and history=='/api/live/history/stats'
        history_capture=self.command=='POST' and path=='/api/live/history/snapshot'
        spread_history=self.command=='GET' and history=='/api/live/spread-history'
        portfolio = self.command == 'GET' and history == '/api/live/portfolio'
        if portfolio or spread_history or history_stats or history_capture or (self.command=='GET' and
                (history in ('/api/live/history','/api/live/position-funding','/api/live/points-cost') or path=='/api/live/entry-sources')):
            token=self.token('fc_session')
            status,result=200,None
            try:
                if portfolio:
                    from urllib.parse import parse_qsl
                    fields = unique(parse_qsl(urlsplit(path).query, keep_blank_values=True, strict_parsing=True, max_num_fields=1))
                    if set(fields) - {'days'}:
                        raise ValueError()
                    if not s.public_read_limit.allow():status,result=429,{'error':'rate_limited'}
                    else:result=s.portfolio.overview(int(fields.get('days', 1)))
                elif history_capture:
                    fields=self.body(set(),('deployment',))
                    if not s.public_read_limit.allow():status,result=429,{'error':'rate_limited'}
                    else:result=s.service.capture_history_balances(**fields)
                elif spread_history:
                    from urllib.parse import parse_qsl
                    fields=unique(parse_qsl(urlsplit(path).query,keep_blank_values=True,strict_parsing=True,max_num_fields=10))
                    pair={'primary','hedge','primary_symbol','hedge_symbol','side'}
                    analysis={'period_days','history_entry_pct','history_exit_pct'}
                    if set(fields) not in (pair,pair|analysis,pair|analysis|{'primary_account','hedge_account'}):
                        raise ValueError()
                    if not s.public_read_limit.allow():status,result=429,{'error':'rate_limited'}
                    else:result=s.service.spread_history(**fields)
                elif history_stats:
                    from urllib.parse import parse_qsl
                    fields=unique(parse_qsl(urlsplit(path).query,keep_blank_values=True,strict_parsing=True,max_num_fields=3))
                    if not {'start','end'} <= set(fields) <= {'start','end','deployment'}:
                        raise ValueError()
                    if not s.public_read_limit.allow():status,result=429,{'error':'rate_limited'}
                    else:result=s.service.history_stats(int(fields['start']),int(fields['end']),fields.get('deployment'))
                elif history in ('/api/live/history','/api/live/position-funding','/api/live/points-cost'):
                    import re
                    from urllib.parse import parse_qsl
                    fields=unique(parse_qsl(urlsplit(path).query,keep_blank_values=True,strict_parsing=True,max_num_fields=1))
                    ident=fields.get('strategy_id')
                    if fields and (ident is None or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',ident)):
                        raise ValueError()
                    funding=history=='/api/live/position-funding'
                    if history=='/api/live/points-cost' and ident is None:raise ValueError()
                    if (funding or ident is not None) and not s.public_read_limit.allow():status,result=429,{'error':'rate_limited'}
                    elif history=='/api/live/points-cost':result=s.service.points_cost(ident)
                    elif funding:result=s.service.position_funding(ident)
                    else:result=s.service.trade_history(ident)
                else:result=s.service.entry_sources()
            except Reject:status,result=409,{'error':'operation_refused'}
            except (ValueError,TypeError):
                # This endpoint has no input fields. A parsing error inside its
                # source reader cannot be attributed to the browser's request.
                if path=='/api/live/entry-sources':status,result=500,{'error':'operation_failed'}
                else:status,result=400,{'error':'invalid_request'}
            except Exception:status,result=500,{'error':'operation_failed'}
            # Original request authority fences success AND errors after slow reads.
            with s.sessions.lock:
                if s.sessions.validate(token)!=csrf:
                    return self.reply(401,{'error':'authentication_required'})
                return self.reply(status,result)
        if self.command=='GET' and path=='/api/live/status':
            import hashlib
            token=self.token('fc_session')
            with s.sessions.lock:
                if s.sessions.validate(token)!=csrf:return self.reply(401,{'error':'authentication_required'})
                result=s.service.status()
                if 'runtime_unlock' in result:
                    result=s.service.status(authority_id=hashlib.sha256(token.encode()).hexdigest())
                return self.reply(200,result)
        runtime_operations={
            '/api/live/unlock-runtime':('unlock_runtime',{'passphrases'}),
            '/api/live/launch':('launch',{'strategy_id','positions_flat_confirmed'}),
            '/api/live/launch-points':('launch_points',{'strategy_id','configs','schedule','positions_flat_confirmed'}),
            '/api/live/save-convergence':('save_convergence',{'config','revision'}),
            '/api/live/launch-convergence':('launch_convergence',{'strategy_id','revision','positions_flat_confirmed'}),
            '/api/live/resume-convergence':('resume_convergence',{'strategy_id','confirmed'}),
            '/api/live/save-restart':('save_restart',{'strategy_id','configs','schedule'}),
            '/api/live/entry-decision':('entry_decision',{'strategy_id','decision','attempt'}),
            '/api/live/launch-exit':('launch_exit',{'strategy_id','confirmed'}),
            '/api/live/inspect-leverage':('inspect_leverage',{'strategy_id'}),
            '/api/live/delete-connection':('delete_connection',{'identity','confirmed'}),
            '/api/live/connection-positions':('connection_positions',{'identity'}),
            '/api/live/unlock-connection':('unlock_connection',{'identity','passphrase'}),
            '/api/live/update-connection':('update_connection',{'identity','deployment','account','api_key_index','secret','passphrase'}),
            '/api/live/delete-strategy':('delete_strategy',{'strategy_id','confirmed'})}
        if self.command=='POST' and path=='/api/live/stop-strategy':
            data=self.body({'strategy_id'})
            token=self.token('fc_session')
            with s.sessions.lock:
                if s.sessions.validate(token)!=csrf:return self.reply(401,{'error':'authentication_required'})
                return self.reply(200,s.service.stop_strategy(**data))
        if self.command=='POST' and path in runtime_operations:
            name,fields=runtime_operations[path]
            return self.runtime_operation(name,fields,self.token('fc_session'),csrf)
        operations={
            '/api/live/markets':('markets',{'primary','hedge'}),
            '/api/live/quote':('quote',{'primary','hedge','primary_symbol','hedge_symbol','side','offset_pct','protection_bps'}),
            '/api/live/configure':('configure',{'config'}),
            '/api/live/prepare':('prepare',{'leg','deployment','account','api_key_index','secret','passphrase'}),
            '/api/live/setup':('setup',{'leg','secret','passphrase'}),
            '/api/live/check':('check',{'passphrases'}),
            '/api/live/start':('start',{'passphrases','confirmation'}),
            '/api/live/lock':('stop',set())}
        if self.command!='POST' or path not in operations:return self.reply(404,{'error':'not_found'})
        name,fields=operations[path]
        if path=='/api/live/lock':
            self.body(fields)
            with s.sessions.lock:
                if s.sessions.validate(self.token('fc_session'))!=csrf:return self.reply(401,{'error':'authentication_required'})
                return self.reply(200,s.service.stop())
        if not s.mutation_limit.allow() or not s.kdf.acquire(blocking=False):return self.reply(429,{'error':'rate_limited'})
        try:
            optional={'quote':('preview_quantity','preview_notional','order_notional'), 'configure':('restart_of',)}
            data=self.body(fields,optional.get(name,()))
            token=self.token('fc_session')
            if s.sessions.validate(token)!=csrf:
                status,result=401,{'error':'authentication_required'}
            else:
                s.service._authorization_lock=s.sessions.lock
                s.service._authorization=lambda:s.sessions.validate(token)==csrf
                if name=='configure':
                    # Capture the original authority before potentially slow HTTP
                    # validation; a lock/logout during it must not renew the epoch.
                    with s.sessions.lock:
                        if s.sessions.validate(token)!=csrf:raise Reject('authority_revoked')
                        with s.service._meta:data['epoch']=s.service._epoch
                # Legacy complete policies remain an internal/CLI contract, never
                # an HTTP bypass for authenticated server-owned account fees.
                if name=='configure' and isinstance(data['config'],dict) and data['config'].get('version')==2:
                    from .entry_cost_policy import quantity_plan
                    from .stepwise import independent,validate_policy
                    intent=data['config'].get('intent')
                    if not isinstance(intent,dict):raise Reject('invalid automatic intent')
                    policy=intent.get('stepwise')
                    validate_policy(policy) if independent(policy) else quantity_plan(policy)
                result=getattr(s.service,name)(**data)
                if isinstance(result,dict) and 'runtime_unlock' in result:
                    import hashlib
                    result['runtime_unlock']=s.service.status(authority_id=hashlib.sha256(token.encode()).hexdigest())['runtime_unlock']
                if s.sessions.validate(token)!=csrf:
                    status,result=401,{'error':'authentication_required'}
                else:status=200
        except Reject as error:
            if name!='prepare' or str(error) not in CONNECTION_ERRORS:raise
            status,result=409,{'error':str(error)}
        finally:s.kdf.release()
        return self.reply(status,result)


def make_server(root,*,host='127.0.0.1',port=8765,origin=None,service_factory=None,session_ttl=3600):
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    if host!='127.0.0.1':raise ValueError('loopback bind required')
    owner=OwnerAuth(root)
    if origin is not None:
        p=urlsplit(origin)
        if (p.scheme not in ('https','http') or not p.hostname or p.username or p.password or p.path or p.query or p.fragment
                or origin!=f'{p.scheme}://{p.netloc}' or p.netloc!=p.netloc.lower()):raise ValueError('exact origin required')
        if p.scheme=='http' and (p.hostname!='127.0.0.1' or p.port!=port):raise ValueError('HTTPS required')
    server=Server((host,port),Handler)
    try:
        server.origin=origin or f'http://127.0.0.1:{server.server_port}'
        server.public_host=urlsplit(server.origin).netloc
        server.secure=server.origin.startswith('https://')
        from .live_strategies import StrategyService
        server.owner=owner;server.service=(service_factory or StrategyService)(root)
        server.sessions=Sessions(server.service.revoke_browser,ttl=session_ttl)
        server.login_limit=RateLimit(5,60);server.mutation_limit=RateLimit(12,60)
        server.public_read_limit=RateLimit(60,60)
        server.kdf=threading.BoundedSemaphore(1)
        if isinstance(server.service, StrategyService):
            from .portfolio import Portfolio
            server.portfolio = Portfolio(root, server.service._history_accounts, server.service._evedex_account_read)
            server.portfolio.worker.start()
        return server
    except BaseException:server.server_close();raise


def main(argv=None):
    parser=argparse.ArgumentParser(description='Single-owner loopback live prototype; restart locked')
    commands=parser.add_subparsers(dest='command',required=True)
    init=commands.add_parser('init');init.add_argument('--root',required=True,type=Path)
    serve=commands.add_parser('serve');serve.add_argument('--root',required=True,type=Path)
    serve.add_argument('--host',default='127.0.0.1');serve.add_argument('--port',type=int,default=8765);serve.add_argument('--origin')
    args=parser.parse_args(argv)
    try:
        resource.setrlimit(resource.RLIMIT_CORE,(0,0))
        if args.command=='init':
            with warnings.catch_warnings():
                warnings.simplefilter('error',getpass.GetPassWarning)
                password=getpass.getpass('Owner password (minimum 12 characters): ')
                if password!=getpass.getpass('Repeat owner password: '):raise ValueError()
            initialize_owner(args.root,password);del password
            print('Owner initialized; execution locked.');return 0
        from .execution_log import configure_execution_logging
        configure_execution_logging()
        server=make_server(args.root,host=args.host,port=args.port,origin=args.origin)
        import signal
        def shutdown(*_):raise KeyboardInterrupt()
        signal.signal(signal.SIGTERM,shutdown)
        try:server.serve_forever()
        finally:server.server_close()
        return 0
    except KeyboardInterrupt:return 0
    except Exception:
        print('Live web operation refused. No automatic cancel or flatten.',file=__import__('sys').stderr);return 1

if __name__=='__main__':raise SystemExit(main())
