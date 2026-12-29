'use strict';

const root = document.documentElement;
const themeButton = document.getElementById('theme');
function applyTheme(dark) {
    root.dataset.theme = dark ? 'dark' : 'light';
    themeButton.setAttribute('aria-pressed', String(dark));
}
applyTheme(root.dataset.theme === 'dark');
themeButton.addEventListener('click', () => {
    applyTheme(root.dataset.theme !== 'dark');
    try { localStorage.setItem('theme', root.dataset.theme); } catch {}
});

document.querySelector('.reveal')?.addEventListener('click', event => {
    const password = document.getElementById('password');
    const visible = password.type === 'password';
    password.type = visible ? 'text' : 'password';
    event.currentTarget.setAttribute('aria-label', visible ? 'Hide password' : 'Show password');
});
document.getElementById('print')?.addEventListener('click', () => window.print());
document.querySelectorAll('.remove').forEach(form => {
    form.addEventListener('submit', event => {
        if (!confirm('Remove this candidate from the ballot?')) event.preventDefault();
    });
});

const timer = document.getElementById('countdown');
if (timer) {
    let remaining;
    let synced;
    function tick() {
        if (remaining === undefined) return;
        const seconds = Math.max(0, Math.ceil((remaining - (performance.now() - synced)) / 1000));
        timer.textContent = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
            .map(value => String(value).padStart(2, '0')).join(':');
    }
    async function sync() {
        try {
            const response = await fetch('/api/deadline');
            if (!response.ok) throw new Error();
            const data = await response.json();
            if (data.isOpen === false) return location.reload();
            const now = Date.parse(response.headers.get('date')) || Date.now();
            remaining = Date.parse(data.deadline) - now;
            synced = performance.now();
            tick();
        } catch {
            if (remaining === undefined) timer.textContent = 'Unavailable';
        }
        setTimeout(sync, remaining < 15000 ? 1000 : 15000);
    }
    sync();
    setInterval(tick, 1000);
}

const voteForm = document.getElementById('vote-form');
if (voteForm) {
    const start = document.getElementById('camera-start');
    const video = document.getElementById('camera-preview');
    const statusLine = document.getElementById('camera-status');
    const submit = document.getElementById('submit-vote');
    const review = document.getElementById('review');
    const choice = document.getElementById('choice');
    let busy = false;
    let confirmed = false;
    document.getElementById('edit-choice').addEventListener('click', () => review.close());
    document.getElementById('confirm-vote').addEventListener('click', () => {
        review.close();
        confirmed = true;
        voteForm.requestSubmit();
        confirmed = false;
    });
    review.addEventListener('close', () => { if (!review.open) choice.textContent = ''; });
    function update() {
        const ready = video.srcObject?.active && video.readyState >= 2;
        submit.disabled = busy || !ready || !voteForm.querySelector(':checked');
        if (ready && !busy) statusLine.textContent = submit.disabled
            ? 'Camera ready. Choose a candidate.' : 'Camera ready. Check your selection before submitting.';
    }
    function stop() {
        if (review.open) review.close();
        video.srcObject?.getTracks().forEach(track => track.stop());
        video.srcObject = null;
        start.hidden = false;
        start.disabled = false;
        submit.disabled = true;
    }
    start.addEventListener('click', async () => {
        start.disabled = true;
        statusLine.textContent = 'Waiting for camera access…';
        try {
            const stream = await navigator.mediaDevices.getUserMedia({ video: true, audio: false });
            stream.getVideoTracks()[0].addEventListener('ended', () => {
                stop();
                statusLine.textContent = 'Camera disconnected. Enable it again to continue.';
            });
            video.srcObject = stream;
            start.hidden = true;
            await video.play();
            update();
        } catch {
            stop();
            statusLine.textContent = 'Camera unavailable. Check camera permissions and use HTTPS or localhost.';
        }
    });
    video.addEventListener('loadeddata', update);
    voteForm.addEventListener('change', update);
    window.addEventListener('pagehide', stop);
    window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
    voteForm.addEventListener('submit', event => {
        if (busy || !video.videoWidth || !video.srcObject?.active) {
            event.preventDefault();
            return;
        }
        if (!confirmed) {
            event.preventDefault();
            choice.textContent = voteForm.querySelector(':checked').closest('label')
                .querySelector('.candidate-name').textContent;
            review.showModal();
            return;
        }
        const canvas = document.getElementById('camera-canvas');
        canvas.width = Math.min(960, video.videoWidth);
        canvas.height = Math.round(canvas.width * video.videoHeight / video.videoWidth);
        canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
        document.getElementById('voter_photo').value = canvas.toDataURL('image/jpeg', 0.8);
        busy = true;
        submit.disabled = true;
        submit.setAttribute('aria-busy', 'true');
        submit.textContent = 'Checking your vote…';
        statusLine.textContent = 'Please keep this page open.';
        video.srcObject.getTracks().forEach(track => track.stop());
    });
}

const units = document.getElementById('units');
if (units) {
    const labels = Array.from(document.querySelectorAll('[data-share]'));
    const counts = labels.map(label => label.textContent);
    units.addEventListener('change', () => {
        labels.forEach((label, i) => {
            label.textContent = units.value === 'percent' ? label.dataset.share : counts[i];
        });
    });
}
