import { google } from 'googleapis';
import { S3Client, PutObjectCommand, HeadObjectCommand } from '@aws-sdk/client-s3';
import { SecretsManagerClient, GetSecretValueCommand } from '@aws-sdk/client-secrets-manager';

const s3 = new S3Client({});
const sm = new SecretsManagerClient({});

async function getSecret(name) {
  const res = await sm.send(new GetSecretValueCommand({ SecretId: name }));
  return JSON.parse(res.SecretString);
}

async function authorize() {
  const creds = await getSecret(process.env.CREDS_SECRET);
  const token = await getSecret(process.env.TOKEN_SECRET);
  const oauth2Client = new google.auth.OAuth2(creds.client_id, creds.client_secret);
  oauth2Client.setCredentials(token);
  return oauth2Client;
}

async function listAllFiles(auth) {
  const drive = google.drive({ version: 'v3', auth });
  const allFiles = [];
  const processedIds = new Set();

  async function processFolder(folderId, folderPath = '') {
    let pageToken = null;
    do {
      const response = await drive.files.list({
        q: `'${folderId}' in parents and trashed=false`,
        fields: 'nextPageToken, files(id, name, mimeType, createdTime, modifiedTime, owners, permissions, sharingUser)',
        pageToken,
        pageSize: 100,
      });
      for (const file of response.data.files) {
        if (processedIds.has(file.id)) continue;
        processedIds.add(file.id);
        const filePath = folderPath ? `${folderPath}/${file.name}` : file.name;
        allFiles.push({ ...file, path: filePath });
        if (file.mimeType === 'application/vnd.google-apps.folder') {
          await processFolder(file.id, filePath);
        }
      }
      pageToken = response.data.nextPageToken;
    } while (pageToken);
  }

  await processFolder('root', 'My Drive');
  return allFiles;
}

async function fileExistsInS3(bucketName, key, modifiedTime) {
  try {
    const head = await s3.send(new HeadObjectCommand({ Bucket: bucketName, Key: key }));
    const existingModified = head.Metadata?.['modified-time'] || '';
    const match = existingModified === modifiedTime;
    console.log(`Dedup check: ${key} | S3: ${existingModified} | Drive: ${modifiedTime} | Skip: ${match}`);
    return match;
  } catch (e) {
    console.log(`Dedup check: ${key} | Not in S3 (${e.name})`);
    return false;
  }
}

async function exportFile(auth, file) {
  const drive = google.drive({ version: 'v3', auth });
  const docs = google.docs({ version: 'v1', auth });

  if (file.mimeType === 'application/vnd.google-apps.document') {
    const doc = await docs.documents.get({ documentId: file.id });
    const content = doc.data.body.content
      .map(el => el.paragraph?.elements?.map(e => e.textRun?.content || '').join('') || '')
      .join('');
    return { content, extension: 'txt' };
  } else if (file.mimeType === 'application/vnd.google-apps.spreadsheet') {
    const res = await drive.files.export({ fileId: file.id, mimeType: 'text/csv' }, { responseType: 'text' });
    return { content: res.data, extension: 'csv' };
  } else if (file.mimeType === 'application/vnd.google-apps.folder') {
    return null;
  } else {
    const res = await drive.files.get({ fileId: file.id, alt: 'media' }, { responseType: 'arraybuffer' });
    return { content: Buffer.from(res.data), extension: file.name.split('.').pop() };
  }
}

export const handler = async (event) => {
  const bucketName = process.env.S3_BUCKET_NAME;
  const auth = await authorize();
  const files = await listAllFiles(auth);

  // Per-user isolation: if user_email is provided, only process files they have access to
  const userEmail = event.user_email || '';
  const userPrefix = userEmail ? `google-drive-export/users/${userEmail.replace('@','_at_')}/` : 'google-drive-export/';

  let success = 0, fail = 0, skipped = 0, denied = 0;
  for (const file of files) {
    if (file.mimeType === 'application/vnd.google-apps.folder') continue;

    // True isolation: check if user has access to this file in Drive
    if (userEmail) {
      const perms = (file.permissions || []).map(p => p.emailAddress).filter(Boolean);
      const ownerEmail = file.owners?.[0]?.emailAddress || '';
      const hasAccess = perms.includes(userEmail) || ownerEmail === userEmail;
      if (!hasAccess) { denied++; continue; }
    }

    const key = userPrefix + file.path;

    // Skip if file already exists with same modified time
    const exists = await fileExistsInS3(bucketName, key, file.modifiedTime);
    if (exists) { skipped++; continue; }

    try {
      const exported = await exportFile(auth, file);
      if (!exported) { fail++; continue; }
      await s3.send(new PutObjectCommand({
        Bucket: bucketName,
        Key: key,
        Body: exported.content,
        Metadata: {
          'original-id': file.id,
          'mime-type': file.mimeType,
          'created-time': file.createdTime,
          'modified-time': file.modifiedTime,
          'owner-email': file.owners?.[0]?.emailAddress || '',
          'owner-name': file.owners?.[0]?.displayName || '',
          'access-list': (file.permissions || []).map(p => p.emailAddress || p.type).filter(Boolean).join(';'),
          'access-roles': (file.permissions || []).map(p => `${p.emailAddress || p.type}:${p.role}`).filter(Boolean).join(';'),
          'triggered-by': userEmail,
        },
      }));
      success++;
    } catch (e) {
      console.error(`Failed: ${file.path}`, e.message);
      fail++;
    }
  }

  return { statusCode: 200, body: { success, fail, skipped, denied, total: files.length, user: userEmail, prefix: userPrefix } };
};
