import os
import json
import boto3

s3 = boto3.client('s3')
glue = boto3.client('glue')
lambda_client = boto3.client('lambda')

BUCKET = os.environ.get('LANDING_BUCKET', 'dfl-gdrive-export-865230233693')

def handler(event, context):
    path = event.get('rawPath', '') or event.get('path', '')
    method = event.get('requestContext', {}).get('http', {}).get('method', 'GET')

    headers = {
        'Content-Type': 'application/json',
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Methods': 'GET,POST,OPTIONS',
        'Access-Control-Allow-Headers': '*'
    }

    if method == 'OPTIONS':
        return {'statusCode': 200, 'headers': headers, 'body': ''}

    # Extract user info from JWT (Cognito)
    # Try multiple paths for JWT claims (HTTP API v2 vs REST API)
    claims = event.get('requestContext', {}).get('authorizer', {}).get('jwt', {}).get('claims', {})
    if not claims:
        claims = event.get('requestContext', {}).get('authorizer', {}).get('claims', {})
    if not claims:
        # Decode from Authorization header directly
        auth_header = event.get('headers', {}).get('authorization', '') or event.get('headers', {}).get('Authorization', '')
        if auth_header:
            try:
                import base64
                payload = auth_header.split('.')[1]
                payload += '=' * (4 - len(payload) % 4)
                claims = json.loads(base64.b64decode(payload))
            except:
                claims = {}
    user_email = claims.get('email', '')
    user_team = claims.get('custom:team', '')
    is_admin = user_team == 'admin'
    print(f'AUTH: email={user_email} team={user_team} admin={is_admin}')

    # User-isolated prefix
    user_prefix = f"users/{user_email.replace('@','_at_')}/" if user_email else ''

    try:
        if path == '/api/files/raw':
            prefix = 'google-drive-export/'
            return respond(200, list_files_by_access(prefix, user_email, user_team, is_admin), headers)

        elif path == '/api/files/landing':
            # Merge both storage and transit landing zones
            storage = list_files_filtered('landing-zone/', user_email, user_team)
            transit = list_files_filtered('landing-zone-transit/', user_email, user_team)
            # Tag each file with its path
            for f in storage.get('files', []): f['processing_path'] = 'storage'
            for f in transit.get('files', []): f['processing_path'] = 'transit'
            merged = storage.get('files', []) + transit.get('files', [])
            return respond(200, {
                'files': merged,
                'count': len(merged),
                'user': user_email,
                'team': user_team,
                'storage_count': storage.get('count', 0),
                'transit_count': transit.get('count', 0),
                'audit': {
                    'granted': storage.get('audit', {}).get('granted', 0) + transit.get('audit', {}).get('granted', 0),
                    'denied': storage.get('audit', {}).get('denied', 0) + transit.get('audit', {}).get('denied', 0)
                }
            }, headers)

        elif path == '/api/files/quarantine':
            prefix = 'quarantine/'
            return respond(200, list_files_by_access(prefix, user_email, user_team, is_admin), headers)

        elif path == '/api/files/view':
            key = event.get('queryStringParameters', {}).get('key', '')
            return respond(200, view_file(key), headers)

        elif path == '/api/files/upload' and method == 'POST':
            return respond(200, get_upload_url(event), headers)

        elif path == '/api/files/direct-upload' and method == 'POST':
            return respond(200, get_direct_upload_url(event, user_email, claims.get('custom:team', '')), headers)

        elif path == '/api/files/download':
            key = event.get('queryStringParameters', {}).get('key', '')
            return respond(200, get_download_url(key), headers)

        elif path == '/api/files/share' and method == 'POST':
            return respond(200, share_files(event, user_email), headers)

        elif path == '/api/files/delete' and method == 'POST':
            return respond(200, delete_file(event), headers)

        elif path == '/api/profiling':
            return respond(200, get_profiling(user_email, user_team, is_admin), headers)

        elif path == '/api/profiling/files':
            return respond(200, get_file_reports(user_email, user_team, is_admin), headers)

        elif path == '/api/catalog':
            return respond(200, get_catalog(), headers)

        elif path == '/api/access':
            return respond(200, get_access_metadata(), headers)

        elif path == '/api/pipeline/schedule' and method == 'POST':
            return respond(200, toggle_schedule(event), headers)

        elif path == '/api/pipeline/schedule':
            return respond(200, get_schedule_status(), headers)

        elif path == '/api/pipeline/transit' and method == 'POST':
            return respond(200, trigger_transit(user_email, user_team), headers)

        elif path == '/api/pipeline/sync-permissions' and method == 'POST':
            res = lambda_client.invoke(FunctionName='dfl-permission-sync', InvocationType='RequestResponse', Payload='{}')
            result = json.loads(res['Payload'].read())
            return respond(200, {'status': 'completed', 'result': result}, headers)

        elif path == '/api/pipeline/gdrive' and method == 'POST':
            return respond(200, trigger_gdrive(user_email), headers)

        elif path == '/api/pipeline/gdrive-direct' and method == 'POST':
            return respond(200, trigger_gdrive_direct(user_email), headers)

        elif path == '/api/pipeline/glue' and method == 'POST':
            return respond(200, trigger_glue(user_email), headers)

        elif path == '/api/pipeline/status':
            return respond(200, get_status(), headers)

        else:
            return respond(404, {'error': 'Not found', 'path': path}, headers)

    except Exception as e:
        return respond(500, {'error': str(e)}, headers)


def respond(code, body, headers):
    return {'statusCode': code, 'headers': headers, 'body': json.dumps(body, default=str)}


dynamodb_resource = boto3.resource('dynamodb')

def get_access_metadata():
    table = dynamodb_resource.Table('document-access-metadata')
    result = table.scan()
    items = result.get('Items', [])
    # Convert sets to lists for JSON serialization
    for item in items:
        for k, v in item.items():
            if isinstance(v, set):
                item[k] = list(v)
    return {'documents': items, 'count': len(items), 'table': 'document-access-metadata'}


def list_files(prefix, user_email=''):
    paginator = s3.get_paginator('list_objects_v2')
    files = []
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        for obj in page.get('Contents', []):
            if not obj['Key'].endswith('/'):
                files.append({
                    'key': obj['Key'],
                    'name': obj['Key'].replace(prefix, ''),
                    'size': obj['Size'],
                    'last_modified': obj['LastModified'].isoformat()
                })
    return {'files': files, 'count': len(files), 'user': user_email}


def list_files_by_access(prefix, user_email, user_team, is_admin):
    """Filter raw/quarantine files by S3 object metadata (access-list, owner-email)"""
    if is_admin:
        return list_files(prefix, user_email)

    paginator = s3.get_paginator('list_objects_v2')
    files = []
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        for obj in page.get('Contents', []):
            key = obj['Key']
            if key.endswith('/') or key.endswith('.error.json'):
                continue
            try:
                head = s3.head_object(Bucket=BUCKET, Key=key)
                meta = head.get('Metadata', {})
                owner = meta.get('owner-email', '')
                access_list = [x for x in meta.get('access-list', '').split(';') if x]

                can_access = (
                    not access_list or
                    user_email in access_list or
                    user_email == owner
                )

                if can_access:
                    files.append({
                        'key': key,
                        'name': key.replace(prefix, ''),
                        'size': obj['Size'],
                        'last_modified': obj['LastModified'].isoformat()
                    })
            except:
                pass
    return {'files': files, 'count': len(files), 'user': user_email, 'team': user_team}


def list_files_filtered(prefix, user_email, user_team):
    """List landing zone files — only show files the user has access to"""
    paginator = s3.get_paginator('list_objects_v2')
    files = []
    audit_log = []
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        for obj in page.get('Contents', []):
            if obj['Key'].endswith('/'):
                continue
            # Read the JSON to check access
            try:
                data = s3.get_object(Bucket=BUCKET, Key=obj['Key'])
                doc = json.loads(data['Body'].read())
                access = doc.get('access_metadata', {})
                access_list = access.get('access_list', [])
                doc_team = access.get('dept_id', '')

                # Access rules (in priority order):
                # 1. Admin sees everything
                # 2. Restricted sensitivity → owner + admin only
                # 3. If access_list has specific users → ONLY those users can see (user isolation)
                # 4. If no access_list → fall back to team/dept matching
                owner = access.get('owner_email', '')
                sensitivity = access.get('sensitivity', 'internal')

                # Restricted files: owner, admin, and access_list members only
                if sensitivity == 'restricted' and user_team != 'admin' and user_email != owner and user_email not in access_list:
                    audit_log.append({
                        'file': obj['Key'],
                        'decision': 'DENIED',
                        'reason': 'restricted_sensitivity',
                        'user': user_email,
                        'origin': {
                            'source': doc.get('source_system', ''),
                            'owner': owner,
                            'drive_id': doc.get('source_metadata', {}).get('original_id', ''),
                            'access_list': access_list,
                            'access_roles': access.get('access_roles', []),
                            'dept_id': doc_team,
                            'sensitivity': sensitivity,
                        }
                    })
                    continue

                # User isolation: if access_list has specific users, only they can see
                if access_list:
                    can_access = (
                        user_team == 'admin' or
                        user_email in access_list or
                        user_email == owner
                    )
                else:
                    # No access_list — fall back to team matching
                    can_access = (
                        user_team == 'admin' or
                        user_email == owner or
                        (user_team and user_team == doc_team)
                    )

                if can_access:
                    reason = 'admin' if user_team == 'admin' else 'team_match' if user_team == doc_team else 'access_list' if user_email in access_list else 'owner' if user_email == owner else 'no_restriction'
                    audit_log.append({
                        'file': obj['Key'],
                        'decision': 'GRANTED',
                        'reason': reason,
                        'user': user_email,
                        'origin': {
                            'source': doc.get('source_system', ''),
                            'owner': owner,
                            'drive_id': doc.get('source_metadata', {}).get('original_id', ''),
                            'access_list': access_list,
                            'access_roles': access.get('access_roles', []),
                            'dept_id': doc_team,
                            'sensitivity': sensitivity,
                        }
                    })
                    files.append({
                        'key': obj['Key'],
                        'name': obj['Key'].replace(prefix, ''),
                        'size': obj['Size'],
                        'last_modified': obj['LastModified'].isoformat(),
                        'team': doc_team,
                        'sensitivity': access.get('sensitivity', ''),
                        'owner': owner,
                        'source': doc.get('source_system', ''),
                        'drive_id': doc.get('source_metadata', {}).get('original_id', ''),
                        'access_roles': access.get('access_roles', [])
                    })
                else:
                    audit_log.append({
                        'file': obj['Key'],
                        'decision': 'DENIED',
                        'reason': 'no_match',
                        'user': user_email,
                        'origin': {
                            'source': doc.get('source_system', ''),
                            'owner': owner,
                            'drive_id': doc.get('source_metadata', {}).get('original_id', ''),
                            'access_list': access_list,
                            'access_roles': access.get('access_roles', []),
                            'dept_id': doc_team,
                            'sensitivity': sensitivity,
                        }
                    })
            except:
                # If can't read, include it (fail open for raw files)
                files.append({
                    'key': obj['Key'],
                    'name': obj['Key'].replace(prefix, ''),
                    'size': obj['Size'],
                    'last_modified': obj['LastModified'].isoformat()
                })

    # Write audit trail to CloudWatch
    if audit_log:
        from datetime import datetime
        print(json.dumps({
            'event': 'access_audit',
            'timestamp': datetime.utcnow().isoformat() + 'Z',
            'application': {
                'user_email': user_email,
                'user_team': user_team,
                'auth_method': 'cognito_jwt',
                'endpoint': 'GET /api/files/landing',
                'dashboard_url': 'http://dfl-dashboard-865230233693.s3-website.ap-south-1.amazonaws.com',
                'api_gateway': 'gnw05dh2n6.execute-api.ap-south-1.amazonaws.com',
                'region': 'ap-south-1',
            },
            'summary': {
                'total_files': len(audit_log),
                'granted': len(files),
                'denied': len(audit_log) - len(files),
            },
            'decisions': audit_log
        }))

    return {'files': files, 'count': len(files), 'user': user_email, 'team': user_team, 'audit': {'granted': len(files), 'denied': len(audit_log) - len(files)}}


def view_file(key):
    if not key:
        return {'error': 'key parameter required'}

    ext = key.rsplit('.', 1)[-1].lower() if '.' in key else ''
    image_types = {'png', 'jpg', 'jpeg', 'gif', 'bmp', 'webp'}

    if ext in image_types:
        # Return presigned URL for images
        url = s3.generate_presigned_url('get_object',
            Params={'Bucket': BUCKET, 'Key': key},
            ExpiresIn=300)
        return {'key': key, 'type': 'image', 'url': url, 'ext': ext}

    obj = s3.get_object(Bucket=BUCKET, Key=key)
    content = obj['Body'].read().decode('utf-8', errors='replace')
    try:
        return {'key': key, 'content': json.loads(content), 'type': 'json'}
    except:
        return {'key': key, 'content': content, 'type': 'text'}


def get_profiling(user_email='', user_team='', is_admin=False):
    try:
        obj = s3.get_object(Bucket=BUCKET, Key='profiling-reports/latest.json')
        report = json.loads(obj['Body'].read())
        if is_admin:
            return report
        # Filter file_reports by user access
        filtered = [fr for fr in report.get('file_reports', []) if _user_can_see_report(fr, user_email, user_team)]
        # Rebuild summary from filtered files
        types, sens, depts, pii_counts = {}, {}, {}, {}
        total_words, total_chars = 0, 0
        for fr in filtered:
            t = fr.get('file_type', '?')
            types[t] = types.get(t, 0) + 1
            s = fr.get('sensitivity', 'internal')
            sens[s] = sens.get(s, 0) + 1
            d = fr.get('department', 'unknown')
            depts[d] = depts.get(d, 0) + 1
            total_words += fr.get('word_count', 0)
            total_chars += fr.get('char_count', 0)
            for p in fr.get('data_quality', {}).get('has_pii', []):
                pii_counts[p] = pii_counts.get(p, 0) + 1
        report['file_reports'] = filtered
        report['summary']['processed'] = len(filtered)
        report['summary']['total_files'] = len(filtered)
        report['file_types'] = types
        report['sensitivity_breakdown'] = sens
        report['department_breakdown'] = depts
        report['pii_summary'] = pii_counts
        report['processed_files'] = [fr.get('file_name', '') for fr in filtered]
        if report.get('data_quality'):
            report['data_quality']['total_words_ingested'] = total_words
            report['data_quality']['total_chars_ingested'] = total_chars
        return report
    except:
        return {'error': 'No profiling report found'}


def _user_can_see_report(fr, user_email, user_team):
    dept = fr.get('department', '')
    sens = fr.get('sensitivity', 'internal')
    if sens == 'restricted':
        return False
    if dept and user_team and dept == user_team:
        return True
    if user_email and user_email in str(fr):
        return True
    return False


def get_upload_url(event):
    body = json.loads(event.get('body', '{}'))
    filename = body.get('filename', 'upload.txt')
    key = f'google-drive-export/My Drive/uploads/{filename}'
    url = s3.generate_presigned_url('put_object',
        Params={'Bucket': BUCKET, 'Key': key, 'ContentType': 'application/octet-stream'},
        ExpiresIn=300)
    return {'upload_url': url, 'key': key}


def get_direct_upload_url(event, user_email, user_team):
    body = json.loads(event.get('body', '{}'))
    filename = body.get('filename', 'upload.txt')
    key = f'direct-upload/{filename}'
    url = s3.generate_presigned_url('put_object',
        Params={
            'Bucket': BUCKET, 'Key': key, 'ContentType': 'application/octet-stream',
            'Metadata': {
                'uploader-email': user_email,
                'uploader-team': user_team,
                'uploader-name': user_email.split('@')[0] if user_email else '',
            }
        },
        ExpiresIn=300)
    return {'upload_url': url, 'key': key, 'path': 'direct → landing zone (skip raw)'}


def share_files(event, sharer_email):
    """Share landing zone files with another user — copies reference to recipient's isolated prefix."""
    from datetime import datetime
    body = json.loads(event.get('body', '{}'))
    keys = body.get('keys', [])
    share_with = body.get('share_with', '')
    role = body.get('role', 'reader')

    if not share_with or not keys:
        return {'error': 'keys and share_with required'}

    recipient_prefix = f"landing-zone/users/{share_with.replace('@','_at_')}/"
    shared = 0
    for key in keys:
        try:
            obj = s3.get_object(Bucket=BUCKET, Key=key)
            doc = json.loads(obj['Body'].read())
            access = doc.get('access_metadata', {})

            # Add recipient to access_list
            access_list = access.get('access_list', [])
            if share_with not in access_list:
                access_list.append(share_with)
                access['access_list'] = access_list

            access_roles = access.get('access_roles', [])
            role_entry = f'{share_with}:{role}'
            if role_entry not in access_roles:
                access_roles.append(role_entry)
                access['access_roles'] = access_roles

            doc['access_metadata'] = access

            # Update original file
            s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(doc, default=str), ContentType='application/json')

            # Copy to recipient's isolated prefix
            fname = key.rsplit('/', 1)[-1]
            shared_key = recipient_prefix + 'shared/' + fname
            doc['shared_by'] = sharer_email
            doc['shared_at'] = datetime.utcnow().isoformat() + 'Z'
            s3.put_object(Bucket=BUCKET, Key=shared_key, Body=json.dumps(doc, default=str), ContentType='application/json')

            shared += 1
        except Exception as e:
            print(f'Share error for {key}: {e}')

    from datetime import datetime
    print(json.dumps({
        'event': 'share_audit',
        'timestamp': datetime.utcnow().isoformat() + 'Z',
        'sharer': sharer_email,
        'shared_with': share_with,
        'role': role,
        'files': keys,
        'count': shared
    }))

    return {'shared': shared, 'share_with': share_with, 'role': role}


def get_download_url(key):
    if not key:
        return {'error': 'key required'}
    url = s3.generate_presigned_url('get_object',
        Params={'Bucket': BUCKET, 'Key': key}, ExpiresIn=300)
    return {'download_url': url, 'key': key}


def delete_file(event):
    body = json.loads(event.get('body', '{}'))
    key = body.get('key', '')
    if not key:
        return {'error': 'key required'}
    s3.delete_object(Bucket=BUCKET, Key=key)
    return {'deleted': key}


def get_file_reports(user_email='', user_team='', is_admin=False):
    try:
        paginator = s3.get_paginator('list_objects_v2')
        reports = []
        for page in paginator.paginate(Bucket=BUCKET, Prefix='profiling-reports/files/'):
            for obj in page.get('Contents', []):
                if obj['Key'].endswith('.report.json'):
                    data = s3.get_object(Bucket=BUCKET, Key=obj['Key'])
                    fr = json.loads(data['Body'].read())
                    if is_admin or _user_can_see_report(fr, user_email, user_team):
                        reports.append(fr)
        return {'file_reports': reports, 'count': len(reports)}
    except:
        return {'error': 'No file reports found'}


def trigger_transit(user_email='', user_team=''):
    payload = json.dumps({'user_email': user_email, 'user_team': user_team})
    res = lambda_client.invoke(FunctionName='dfl-transit-processor', InvocationType='RequestResponse', Payload=payload)
    result = json.loads(res['Payload'].read())
    return {'status': 'completed', 'path': 'transit', 'user': user_email, 'result': result}


def trigger_gdrive(user_email=''):
    """Path 1: G-Drive export scoped to user's accessible files."""
    payload = json.dumps({'user_email': user_email})
    res = lambda_client.invoke(FunctionName='google-drive-to-s3-export', InvocationType='RequestResponse', Payload=payload)
    result = json.loads(res['Payload'].read())
    return {'status': 'completed', 'result': result, 'user': user_email}


def trigger_gdrive_direct(user_email=''):
    """Path 2: Pull from G-Drive (user-scoped) and process directly to landing zone."""
    # Step 1: Run G-Drive export scoped to user
    payload = json.dumps({'user_email': user_email})
    res = lambda_client.invoke(FunctionName='google-drive-to-s3-export', InvocationType='RequestResponse', Payload=payload)
    gdrive_result = json.loads(res['Payload'].read())

    # Step 2: Process files from user's isolated prefix
    user_prefix = f"users/{user_email.replace('@','_at_')}/" if user_email else ''
    raw_prefix = f'google-drive-export/{user_prefix}'
    paginator = s3.get_paginator('list_objects_v2')
    processed = 0
    for page in paginator.paginate(Bucket=BUCKET, Prefix=raw_prefix):
        for obj in page.get('Contents', []):
            if obj['Key'].endswith('/'):
                continue
            try:
                lambda_client.invoke(
                    FunctionName='dfl-direct-ingest',
                    InvocationType='RequestResponse',
                    Payload=json.dumps({'key': obj['Key'], 'user_email': user_email})
                )
                processed += 1
            except Exception as e:
                print(f"Direct ingest failed for {obj['Key']}: {e}")

    return {
        'status': 'completed',
        'path': 'direct (user-isolated)',
        'gdrive_export': gdrive_result.get('body', gdrive_result),
        'direct_processed': processed,
        'user': user_email
    }


def toggle_schedule(event):
    events_client = boto3.client('events')
    body = json.loads(event.get('body', '{}'))
    action = body.get('action', 'status')
    if action == 'enable':
        events_client.enable_rule(Name='dfl-gdrive-schedule')
        return {'schedule': 'enabled', 'interval': 'every 6 hours'}
    elif action == 'disable':
        events_client.disable_rule(Name='dfl-gdrive-schedule')
        return {'schedule': 'disabled'}
    return get_schedule_status()


def get_catalog():
    glue_client = boto3.client('glue')
    try:
        table = glue_client.get_table(DatabaseName='dfl_data_catalog', Name='landing_zone')
        columns = [{'name': c['Name'], 'type': c['Type']} for c in table['Table']['StorageDescriptor']['Columns']]
        location = table['Table']['StorageDescriptor']['Location']
        # Count files in landing zone
        paginator = s3.get_paginator('list_objects_v2')
        count = 0
        for page in paginator.paginate(Bucket=BUCKET, Prefix='landing-zone/'):
            count += len([o for o in page.get('Contents', []) if not o['Key'].endswith('/')])
        return {
            'database': 'dfl_data_catalog',
            'table': 'landing_zone',
            'location': location,
            'columns': columns,
            'record_count': count
        }
    except Exception as e:
        return {'error': str(e)}


def get_schedule_status():
    events_client = boto3.client('events')
    rule = events_client.describe_rule(Name='dfl-gdrive-schedule')
    return {'schedule': rule['State'].lower(), 'interval': rule.get('ScheduleExpression', '')}


def trigger_glue(user_email=''):
    user_prefix = f"users/{user_email.replace('@','_at_')}/" if user_email else ''
    args = {'--user_prefix': user_prefix} if user_prefix else {}
    res = glue.start_job_run(JobName='dfl-preprocessing', Arguments=args)
    return {'status': 'started', 'run_id': res['JobRunId'], 'user': user_email, 'prefix': user_prefix}


def get_status():
    res = glue.get_job_runs(JobName='dfl-preprocessing', MaxResults=5)
    runs = [{'status': r['JobRunState'], 'started': r['StartedOn'].isoformat(),
             'completed': r.get('CompletedOn', '').isoformat() if r.get('CompletedOn') else 'running',
             'error': r.get('ErrorMessage', '')} for r in res['JobRuns']]
    return {'runs': runs}
