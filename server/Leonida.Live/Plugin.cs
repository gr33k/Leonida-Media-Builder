using System.Net;
using MediaBrowser.Common.Configuration;
using MediaBrowser.Common.Plugins;
using MediaBrowser.Controller;
using MediaBrowser.Model.Plugins;
using MediaBrowser.Model.Serialization;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.LeonidaLive;

public sealed class Plugin(IApplicationPaths paths, IXmlSerializer xml)
    : BasePlugin<BasePluginConfiguration>(paths, xml)
{
    public override string Name => "Leonida Live";
    public override Guid Id => new("b29754f4-0df5-4168-b44e-0b0a73900c28");
    public override string Description => "Tune a Jellyfin channel when selected in Leonida TV.";
}

[ApiController, Authorize, Route("Leonida")]
public sealed class LeonidaController(IServerApplicationHost host, ILogger<LeonidaController> log)
    : ControllerBase
{
    [HttpGet("Capabilities")]
    public IActionResult Capabilities() => Ok(new { LeonidaLive = 1 });

    [HttpGet("Live/{channelId:guid}.ts")]
    public async Task Play(Guid channelId, [FromQuery] Guid userId, [FromQuery] string apiKey)
    {
        if (userId == Guid.Empty || !Guid.TryParseExact(apiKey, "N", out _))
        {
            Response.StatusCode = StatusCodes.Status400BadRequest;
            return;
        }

        // Never forward credentials to the inbound host, a proxy or a redirect.
        var root = new UriBuilder("http", IPAddress.Loopback.ToString(), host.HttpPort,
            Request.PathBase.Value?.TrimEnd('/') + "/").Uri;
        using var client = new HttpClient(new SocketsHttpHandler
        {
            UseProxy = false, AllowAutoRedirect = false, UseCookies = false
        }) { BaseAddress = root, Timeout = TimeSpan.FromSeconds(45) };
        Response.Headers.CacheControl = "no-store";
        Response.Headers["X-Accel-Buffering"] = "no";
        try
        {
            await LiveStream.CopyAsync(client, channelId, userId, apiKey, Response, log,
                HttpContext.RequestAborted);
        }
        catch (Exception e) when (e is HttpRequestException or IOException or OperationCanceledException
                                 or System.Text.Json.JsonException)
        {
            if (HttpContext.RequestAborted.IsCancellationRequested) return;
            log.LogWarning("Live TV playback failed for {Channel}: {Failure}", channelId, e.GetType().Name);
            if (Response.HasStarted) HttpContext.Abort();
            else Response.StatusCode = StatusCodes.Status502BadGateway;
        }
    }
}
