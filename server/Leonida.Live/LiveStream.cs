using System.Net.Http.Json;
using System.Text.Json;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.LeonidaLive;

internal static class LiveStream
{
    internal static async Task CopyAsync(HttpClient client, Guid channel, Guid user, string key,
        HttpResponse response, ILogger log, CancellationToken disconnected)
    {
        var device = $"LeonidaTV{Guid.NewGuid():N}";
        client.DefaultRequestHeaders.Add("Authorization",
            $"MediaBrowser Client=\"Leonida\", Device=\"PS5\", DeviceId=\"{device}\", Version=\"1\", Token=\"{key}\"");
        var item = channel.ToString("N");
        var metadata = await client.GetFromJsonAsync<JsonElement>(
            $"LiveTv/Channels/{item}?UserId={user:N}", disconnected);
        if (metadata.GetProperty("Type").GetString() != "TvChannel")
        {
            response.StatusCode = StatusCodes.Status404NotFound;
            return;
        }

        // Finish negotiation even if the viewer disconnects while the tuner is starting:
        // we need the returned id to release our own session.
        var profile = new
        {
            UserId = user, AutoOpenLiveStream = true, IsPlayback = true,
            EnableDirectPlay = false, EnableDirectStream = false, MaxStreamingBitrate = 3500000,
            DeviceProfile = new
            {
                Name = "LeonidaTV", MaxStreamingBitrate = 3500000,
                TranscodingProfiles = new[] { new { Type = "Video", Container = "ts", Protocol = "http",
                    VideoCodec = "h264", AudioCodec = "aac", Context = "Streaming" } }
            }
        };
        using var opened = await client.PostAsJsonAsync($"Items/{item}/PlaybackInfo", profile);
        opened.EnsureSuccessStatusCode();
        var info = await opened.Content.ReadFromJsonAsync<JsonElement>();
        var session = info.GetProperty("MediaSources").EnumerateArray()
            .Select(s => s.TryGetProperty("LiveStreamId", out var id) ? id.GetString() : null)
            .FirstOrDefault(id => !string.IsNullOrEmpty(id));
        if (session is null)
        {
            response.StatusCode = StatusCodes.Status503ServiceUnavailable;
            return;
        }

        var idParam = Uri.EscapeDataString(session);
        try
        {
            var path = $"Videos/{item}/stream.ts?LiveStreamId={idParam}&DeviceId={device}" +
                "&VideoCodec=h264&AudioCodec=aac&VideoBitRate=3000000&AudioBitRate=128000" +
                "&MaxHeight=720&MaxWidth=1280&MaxFramerate=30&MaxVideoBitDepth=8" +
                "&AudioChannels=2&TranscodingMaxAudioChannels=2&AudioSampleRate=48000";
            using var video = await client.GetAsync(path, HttpCompletionOption.ResponseHeadersRead, disconnected);
            video.EnsureSuccessStatusCode();
            response.ContentType = "video/mp2t";
            await using var source = await video.Content.ReadAsStreamAsync(disconnected);
            await source.CopyToAsync(response.Body, 64 * 1024, disconnected);
        }
        finally
        {
            try
            {
                using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));
                using var closed = await client.PostAsync($"LiveStreams/Close?LiveStreamId={idParam}",
                    null, timeout.Token);
                closed.EnsureSuccessStatusCode();
            }
            catch (Exception e) when (e is HttpRequestException or OperationCanceledException)
            {
                log.LogWarning("Could not close the tuner for channel {Channel}: {Failure}",
                    channel, e.GetType().Name);
            }
        }
    }
}
